"""The runtime orchestrator against Postgres, with scripted model replies (the real LLM client over a
fake Ollama transport) and a fake cad-mcp that serves the real tool schemas and registers exports
through the real ingest service. Runs commit for real (the orchestrator commits around every model
and tool call), so these tests use a committed, seeded test database that they clean up."""
from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app import seed
from app.audit import events as ev
from app.audit.actor import Actor
from app.models.agent import Agent, AgentVersion
from app.models.design import DesignVersion
from app.models.enums import AgentStatus, RunStatus
from app.models.orchestrator import OrchestratorRun, OrchestratorStep
from app.models.validation import ValidationResult
from app.rules import LoadedRules, Rules
from app.schemas.designs import IngestIn
from app.services import (
    agent_service,
    audit_service,
    design_service,
    markdown_service,
    orchestrator_service as orch,
    run_service,
    validation_service,
)
from app.schemas.agents import IOField
from app.services.cad_tools import CadToolError, CadToolUnavailable, section_schemas
from tests.conftest import FakeStorage, make_llm, ollama_reply
from tests.graph_helpers import default_design, export_body, seed_design, validate, variant
from tests.test_validation_unit import RULE_VALUES

TOOLS = json.loads((Path(__file__).parent / "data" / "cad_mcp_tools.json").read_text())
RUNS = "/api/v1/orchestrator/runs"
HANDLE = "ergonomics_handle_agent"
VALIDATION = "validation_agent"
DEFAULT_SPEC = default_design()["spec"]
WALL_FAIL = "dfm.min_wall_thickness: measured 0.80 mm < minimum 1.00 mm"


class Crash(BaseException):
    """Stands in for the process dying mid-step: nothing in the orchestrator catches it."""


# ---------------------------------------------------------------------------- fakes


class FakeCad:
    """cad-mcp: the real tool schemas; build tools answer with a few metrics; the export registers
    the spec as the next design version through design_service, as cad-mcp's ingest call does."""

    def __init__(self, factory: sessionmaker[Session], storage: FakeStorage) -> None:
        self.factory = factory
        self.storage = storage
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}
        self.lock_checks = 0

    def lock_free(self) -> None:
        """Fails (lock timeout) if the orchestrator holds the audit lock, i.e. an open transaction
        with audit writes, while it waits on cad-mcp."""
        audit_service.record_committed("test.lock_probe", session_factory=self.factory, lock_timeout_ms=500)
        self.lock_checks += 1

    def list_tools(self) -> list[dict[str, Any]]:
        self.lock_free()
        return copy.deepcopy(TOOLS)

    def call(self, name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self.lock_free()
        self.calls.append((name, copy.deepcopy(arguments)))
        if name in self.errors:
            raise self.errors[name]
        if name == "export_step_iges":
            return self.export(arguments)
        handle = arguments.get("handle", {})
        return {
            "assumed_defaults": {},
            "part": {"is_valid": True, "solid_count": 1},
            "handle": {"length_mm": handle.get("length_mm"), "min_wall_thickness_mm": handle.get("wall_thickness_mm")},
            "features": [{"name": "handle"}],
        }

    def export(self, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = arguments["spec"]
        data = variant(wall=spec["handle"]["wall_thickness_mm"])
        data["spec"] = copy.deepcopy(spec)
        data["metrics"]["handle"]["length_mm"] = spec["handle"]["length_mm"]
        design_id = uuid.UUID(arguments["design_id"]) if arguments.get("design_id") else None
        body = export_body(self.storage, data, design_id=design_id, parent_version=arguments.get("parent_version"),
                           name=arguments.get("design_name", "toothbrush"))  # fmt: skip
        body["run_id"] = arguments.get("run_id")
        with self.factory() as session:
            result = design_service.ingest_export(session, IngestIn.model_validate(body), Actor.system("cad-mcp"))
            session.commit()
            version = result.version
            return {"design_id": str(version.design_id), "version": version.version, "created": result.created,
                    "artifacts": [{"artifact_id": str(a.id), "kind": a.kind.value} for a in version.artifacts]}  # fmt: skip


@dataclass
class World:
    factory: sessionmaker[Session]
    storage: FakeStorage
    design_id: uuid.UUID
    cad: FakeCad
    llm_lock_checks: list[str] = field(default_factory=list)

    def llm(self, *replies: Any, crash_at: int | None = None) -> Any:
        """The real LLM client over scripted replies. Every model call first checks that the audit
        lock is free; call number `crash_at` (1-based) kills the 'process' instead."""
        client, fake = make_llm(*replies)
        original = client._post

        def post(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
            audit_service.record_committed("test.lock_probe", session_factory=self.factory, lock_timeout_ms=500)
            self.llm_lock_checks.append(payload["model"])
            if crash_at is not None and len(self.llm_lock_checks) == crash_at:
                raise Crash()
            return original(payload, **kw)

        client._post = post  # type: ignore[method-assign]
        return client, fake

    def session(self) -> Session:
        return self.factory()

    def run(self, prompt: str = "Make the handle 10 mm longer", *, design: bool = True, **kw: Any) -> uuid.UUID:
        with self.session() as s:
            o, _ = orch.create_run(s, Actor.user("operator"), prompt=prompt,
                                   design_id=self.design_id if design else None, **kw)  # fmt: skip
            return o.run_id

    def execute(self, run_id: uuid.UUID, *replies: Any, crash_at: int | None = None) -> tuple[OrchestratorRun, Any]:
        client, fake = self.llm(*replies, crash_at=crash_at)
        orch.execute(run_id, factory=self.factory, llm=client, tools=self.cad)
        with self.session() as s:
            return s.get(OrchestratorRun, run_id), fake


REGISTRY_TABLES = (
    "agent_factory_requests", "agent_versions", "agents", "registry_item_versions", "registry_items",
    "markdown_versions", "markdown_docs",
)  # fmt: skip


@pytest.fixture
def world(engine: Engine, clean_designs: None, fake_storage: FakeStorage, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    def wipe_registry() -> None:
        with engine.begin() as conn:
            for table in REGISTRY_TABLES:
                conn.execute(text(f"DELETE FROM {table}"))

    wipe_registry()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        seed.run_seed(s)
        s.commit()
    design_id = seed_design(engine, fake_storage, [default_design()])
    loaded = LoadedRules(Rules.model_validate(RULE_VALUES), "f" * 64, "test")
    monkeypatch.setattr(validation_service, "current_rules", lambda: loaded)
    # v1 is validated, so it is the regression baseline of what the runs build (as on a real design
    # with history). With the threshold null, a measured deviation is a flag.
    validate(engine, design_id, 1)
    monkeypatch.setattr(orch, "current_rules", lambda: loaded)
    monkeypatch.setattr(orch, "session_factory", lambda: factory)
    yield World(factory, fake_storage, design_id, FakeCad(factory, fake_storage))
    wipe_registry()


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    queued: list[uuid.UUID] = []
    monkeypatch.setattr(orch, "submit", queued.append)
    return queued


# ------------------------------------------------------------------ scripted replies


def reply(obj: Any) -> dict[str, Any]:
    return ollama_reply(json.dumps(obj))


def published(world: World) -> dict[str, int]:
    with world.session() as s:
        rows = s.execute(
            select(Agent.name, AgentVersion.version)
            .join(AgentVersion, AgentVersion.agent_id == Agent.id)
            .where(AgentVersion.status == AgentStatus.published)
        ).all()
    return {name: version for name, version in rows}


def plan(world: World, steps: list[tuple[str, str, list[str]]], gaps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A valid planner reply: the given steps, every other published agent skipped."""
    versions = published(world)
    gaps = gaps or []
    used = [agent for _, agent, _ in steps]
    return reply({
        "requirements": [{"need": f"work of {a}", "covered_by": a, "why": "its outputs"} for a in used]
        + [{"need": g["capability"], "covered_by": None, "why": "no agent outputs it"} for g in gaps],
        "steps": [{"step_id": sid, "agent_name": a, "agent_version": versions[a], "purpose": f"do the {a} part",
                   "depends_on": deps, "reason": "its outputs"} for sid, a, deps in steps],
        "skipped_agents": [{"agent_name": n, "reason": "not needed"} for n in versions if n not in used],
        "gaps": gaps,
        "notes": [],
    })  # fmt: skip


def handle_reply(**handle: Any) -> dict[str, Any]:
    return reply({
        "tool_arguments": {"handle": {**DEFAULT_SPEC["handle"], **handle}, "neck": DEFAULT_SPEC["neck"],
                           "cavity": DEFAULT_SPEC["cavity"]},
        "handle_parameters": {"length_mm": DEFAULT_SPEC["handle"]["length_mm"], "notes": "as asked", **handle},
    })  # fmt: skip


def validation_reply() -> dict[str, Any]:
    return reply({"validation_report": {"gates": [{"gate": "dfm", "rule": "wall", "value": 1.6, "limit": 1.0,
                                                    "verdict": "pass"}], "expected_overall": "flag", "notes": "ok"}})  # fmt: skip


HANDLE_THEN_VALIDATION = [("s1", HANDLE, []), ("s2", VALIDATION, ["s1"])]


def steps(world: World, run_id: uuid.UUID) -> list[OrchestratorStep]:
    with world.session() as s:
        return orch.steps_of(s, run_id)


def events(world: World, run_id: uuid.UUID) -> list[Any]:
    with world.session() as s:
        return audit_service.list_events(s, run_id=run_id, limit=10_000)


def run_status(world: World, run_id: uuid.UUID) -> RunStatus:
    with world.session() as s:
        return run_service.get_run(s, run_id).status


def versions_of(world: World, design_id: uuid.UUID) -> list[DesignVersion]:
    with world.session() as s:
        return list(s.scalars(select(DesignVersion).where(DesignVersion.design_id == design_id).order_by(DesignVersion.version)))


# =========================================================================== success


def test_a_handle_change_becomes_a_validated_new_version(world: World) -> None:
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), handle_reply(length_mm=160), validation_reply())

    assert o.status == "succeeded_with_flags", (o.error, o.outcome)  # regression: deviation, no threshold
    assert run_status(world, run_id) == RunStatus.succeeded
    assert o.spec_changes == [{"path": "handle.length_mm", "from": 150.0, "to": 160}]
    assert (o.design_id, o.design_version) == (world.design_id, 2)
    v2 = versions_of(world, world.design_id)[-1]
    assert v2.version == 2 and v2.parent_version == 1 and v2.run_id == run_id
    assert v2.spec["handle"]["length_mm"] == 160 and {a.kind.value for a in v2.artifacts} == {"step", "iges"}
    with world.session() as s:
        results = list(s.scalars(select(ValidationResult).where(ValidationResult.validation_run_id == o.validation_run_id)))
    assert len(results) == 20 and not [r for r in results if r.status == "fail"]
    assert o.outcome["validation"]["rule_count"] == 20 and o.outcome["validation"]["overall_status"] == "passed_with_flags"
    assert "regression.max_deviation" in [r["rule"] for r in o.outcome["validation"]["flagged"]]

    # The model calls: the planner, then one worker call per step with the agent's own instructions.
    planner_call, handle_call, validation_call = fake.requests
    assert planner_call["model"] == "qwen3:8b" and handle_call["model"] == "qwen3:4b" and handle_call["think"] is False
    assert handle_call["options"]["num_ctx"] == 8192
    assert handle_call["messages"][0]["content"] == seed.AGENTS[0].prompt
    schema = handle_call["format"]
    assert schema["required"] == ["tool_arguments", "handle_parameters"]
    assert schema["properties"]["tool_arguments"]["required"] == ["handle", "neck", "cavity"]
    assert schema["properties"]["tool_arguments"]["properties"]["handle"]["required"] == [
        "length_mm", "grip_diameter_mm", "draft_angle_deg", "wall_thickness_mm", "end_cap_length_mm",
    ]  # fmt: skip
    assert "handle_geometry" not in schema["properties"]  # a cad_ref: the orchestrator fills it
    assert '"wall_thickness_min_mm": 1.0' in handle_call["messages"][1]["content"]
    assert validation_call["format"]["required"] == ["validation_report"]

    # One deterministic build call for the tool step, then the export; none for the spec-only step.
    assert [c[0] for c in world.cad.calls] == ["build_handle", "export_step_iges"]
    assert world.cad.calls[0][1]["handle"]["length_mm"] == 160
    export = world.cad.calls[1][1]
    assert export["design_id"] == str(world.design_id) and export["parent_version"] == 1 and export["run_id"] == str(run_id)
    assert export["spec"]["handle"]["length_mm"] == 160 and export["spec"]["seal"] == DEFAULT_SPEC["seal"]
    # The audit lock was free during every model and tool call.
    assert world.llm_lock_checks == ["qwen3:8b", "qwen3:4b", "qwen3:4b"] and world.cad.lock_checks >= 3

    s1, s2 = steps(world, run_id)
    assert (s1.kind, s1.tool_name, s1.status, s2.kind, s2.tool_name, s2.status) == (
        "tool", "build_handle", "succeeded", "spec_only", None, "succeeded")  # fmt: skip
    assert s1.spec_changes == o.spec_changes and s2.spec_changes == []
    assert s1.output["handle_geometry"]["tool"] == "build_handle" and s1.tool_result["handle"]["length_mm"] == 160
    assert s2.output["validation_report"]["expected_overall"] == "flag"
    assert s1.llm_attempts == 1 and s1.llm_latency_ms is not None and s1.tool_latency_ms is not None

    # The trace: step events nest the model and tool calls; everything is one run; the chain verifies.
    evs = events(world, run_id)
    types = [e.event_type for e in evs]
    for t in (ev.RUN_CREATED, ev.RUN_PLANNING, ev.PLAN_CREATED, ev.RUN_STEP_STARTED, ev.LLM_CALL, ev.MCP_TOOL_CALL,
              ev.RUN_STEP_COMPLETED, ev.RUN_VERSION_CREATED, ev.RUN_VALIDATION_COMPLETED, ev.RUN_COMPLETED, ev.RUN_FINISHED):
        assert t in types, t
    assert [e.seq for e in evs] == sorted(e.seq for e in evs)
    started = {e.inputs["step_id"]: e.id for e in evs if e.event_type == ev.RUN_STEP_STARTED}
    worker_calls = [e for e in evs if e.event_type == ev.LLM_CALL and e.parent_event_id in started.values()]
    assert [e.parent_event_id for e in worker_calls] == [started["s1"], started["s2"]]
    build = next(e for e in evs if e.event_type == ev.MCP_TOOL_CALL and e.inputs["tool"] == "build_handle")
    assert build.parent_event_id == started["s1"]
    completed = next(e for e in evs if e.event_type == ev.RUN_COMPLETED)
    assert completed.output["status"] == "succeeded_with_flags"
    with world.session() as s:
        assert audit_service.verify_chain(s)["ok"]


def test_without_a_design_it_starts_from_cad_mcp_defaults(world: World) -> None:
    run_id = world.run("Design a toothbrush with a 2.2 mm wall", design=False)
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply(wall_thickness_mm=2.2))
    # A new design has no validated earlier version: regression passes ("becomes the baseline").
    assert o.status == "succeeded", (o.error, o.outcome)
    assert o.base_spec["handle"] == {"length_mm": 150, "grip_diameter_mm": 26, "draft_angle_deg": 1.5,
                                     "wall_thickness_mm": 1.6, "end_cap_length_mm": 12}  # fmt: skip
    assert o.spec_changes == [{"path": "handle.wall_thickness_mm", "from": 1.6, "to": 2.2}]
    assert o.design_id != world.design_id and o.design_version == 1
    assert "design_id" not in world.cad.calls[-1][1] and world.cad.calls[-1][1]["design_name"] == "toothbrush"


def test_a_spec_only_step_changes_no_geometry(world: World) -> None:
    run_id = world.run("Review the design against the rules")
    o, _ = world.execute(run_id, plan(world, [("s1", VALIDATION, [])]), validation_reply())
    assert o.status == "succeeded" and o.design_version is None and o.validation_run_id is None
    assert o.outcome["geometry"] == "unchanged" and o.spec_changes == []
    (s1,) = steps(world, run_id)
    assert s1.kind == "spec_only" and s1.output["validation_report"]["notes"] == "ok"
    assert world.cad.calls == [] and len(versions_of(world, world.design_id)) == 1


def test_factory_agents_are_spec_only_whatever_tools_they_name(world: World) -> None:
    """A factory agent bound to cad_mcp with several build tools still only delivers a spec."""
    from app.models.enums import ItemKind
    from app.schemas.agents import Binding, IOField, Manifest

    with world.session() as s:
        agent = agent_service.create_agent(s, "travel_case_spec_agent")
        manifest = Manifest(summary="Sizes a travel case.", inputs=[IOField(name="brush_length_mm", type="number")],
                            outputs=[IOField(name="case_parameters", type="object")],
                            tools=["build_handle", "build_cavity"], skills=[], tags=["case"])  # fmt: skip
        ver = agent_service.create_version(s, agent, "# travel case\nReply with JSON.", manifest,
                                           [Binding(kind=ItemKind.mcp_server, name="cad_mcp", version=1)],
                                           provenance={"origin": "agent-factory"})  # fmt: skip
        agent_service.record_test_result(s, agent, ver.version, True, "auto-test")
        agent_service.transition(s, agent, ver.version, AgentStatus.testing)
        agent_service.transition(s, agent, ver.version, AgentStatus.published)
        s.commit()
    run_id = world.run("Add a travel case")
    o, fake = world.execute(run_id, plan(world, [("s1", "travel_case_spec_agent", [])]),
                            reply({"case_parameters": {"length_mm": 210}}))  # fmt: skip
    assert o.status == "succeeded", o.error
    (s1,) = steps(world, run_id)
    assert (s1.kind, s1.tool_name, s1.output) == ("spec_only", None, {"case_parameters": {"length_mm": 210}})
    assert fake.requests[1]["format"]["required"] == ["case_parameters"] and world.cad.calls == []


def test_a_tool_step_that_changes_nothing_builds_nothing(world: World) -> None:
    run_id = world.run("Check the handle")
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply())
    assert o.status == "succeeded" and o.design_version is None and o.spec_changes == []
    assert [c[0] for c in world.cad.calls] == ["build_handle"] and len(versions_of(world, world.design_id)) == 1


def test_echo_drift_is_recorded_not_hidden(world: World) -> None:
    run_id = world.run()
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply(length_mm=160, grip_diameter_mm=27))
    assert {c["path"] for c in o.spec_changes} == {"handle.length_mm", "handle.grip_diameter_mm"}
    assert steps(world, run_id)[0].spec_changes == o.spec_changes


# ================================================================ consistency check


def reported_and_sent(reported: dict[str, Any], **sent: Any) -> dict[str, Any]:
    """A handle reply whose handle_parameters say `reported` and whose tool_arguments send `sent`."""
    return reply({
        "tool_arguments": {"handle": {**DEFAULT_SPEC["handle"], **sent}, "neck": DEFAULT_SPEC["neck"],
                           "cavity": DEFAULT_SPEC["cavity"]},
        "handle_parameters": {**{k: DEFAULT_SPEC["handle"][k] for k in ("length_mm", "grip_diameter_mm",
                              "wall_thickness_mm", "draft_angle_deg")}, "notes": "n", **reported},
    })  # fmt: skip


def test_reported_values_that_agree_with_the_tool_arguments_pass_first_time(world: World) -> None:
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), reported_and_sent({"length_mm": 160}, length_mm=160))
    assert o.status == "succeeded_with_flags", o.error
    (s1,) = steps(world, run_id)
    assert s1.llm_attempts == 1 and s1.warnings == [] and len(fake.requests) == 2
    assert [c["path"] for c in s1.spec_changes] == ["handle.length_mm"]


def test_a_mismatch_goes_back_to_the_model_and_the_corrected_reply_is_used(world: World) -> None:
    length = DEFAULT_SPEC["handle"]["length_mm"]
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, [("s1", HANDLE, [])]),
                            reported_and_sent({"length_mm": length + 10}),  # reports the change, sends the old value
                            reported_and_sent({"length_mm": length + 10}, length_mm=length + 10))  # fmt: skip
    assert o.status == "succeeded_with_flags", o.error
    feedback = fake.requests[2]["messages"][-1]["content"]
    assert (f"'handle_parameters.length_mm' reports {length + 10!r} but 'tool_arguments.handle.length_mm' "
            f"sends {length!r}: they must agree") in feedback  # fmt: skip
    (s1,) = steps(world, run_id)
    assert s1.llm_attempts == 2 and s1.output["tool_arguments"]["handle"]["length_mm"] == length + 10
    assert [(c["path"], c["to"]) for c in s1.spec_changes] == [("handle.length_mm", length + 10)]
    call = next(e for e in events(world, run_id) if e.event_type == ev.LLM_CALL and e.actor_name.startswith(HANDLE))
    assert call.event_metadata["attempts"] == 2 and call.event_metadata["attempt_log"][0]["ok"] is False


def test_a_mismatch_after_three_attempts_fails_the_step_with_it(world: World) -> None:
    length = DEFAULT_SPEC["handle"]["length_mm"]
    bad = reported_and_sent({"length_mm": length + 10})
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), bad, bad, bad)
    assert o.status == "failed" and "the agent gave no valid output after 3 attempts" in o.error
    assert f"'handle_parameters.length_mm' reports {length + 10!r} but 'tool_arguments.handle.length_mm' sends {length!r}" in o.error
    s1, s2 = steps(world, run_id)
    assert (s1.status, s2.status) == ("failed", "skipped") and world.cad.calls == [] and len(fake.requests) == 4


def test_the_section_is_chosen_by_shared_field_names_and_computed_values_are_not_compared() -> None:
    import json as _json

    tools = {t["name"]: t for t in _json.loads((Path(__file__).parent / "data" / "cad_mcp_tools.json").read_text())}
    cavity = section_schemas(tools["build_cavity"])
    outputs = [IOField(name="margin_report", type="object"), IOField(name="cavity_parameters", type="object")]
    sent = {"cavity": {**DEFAULT_SPEC["cavity"]}, "handle": {**DEFAULT_SPEC["handle"]}}
    data = {orch.TOOL_ARGUMENTS: sent,
            # computed only: shares nothing with any section
            "margin_report": {"cavity_diameter_mm": 17.0, "expected_margin_percent": 12, "notes": "x"},
            # 2 fields of cavity, 0 of handle: compared against cavity; the computed key is ignored
            "cavity_parameters": {"envelope_diameter_mm": 99, "radial_clearance_mm": sent["cavity"]["radial_clearance_mm"],
                                  "cavity_diameter_mm": 1234}}  # fmt: skip
    problems, skipped = orch.check_consistency(outputs, data, cavity)
    assert problems == [f"'cavity_parameters.envelope_diameter_mm' reports 99 but 'tool_arguments.cavity.envelope_diameter_mm' "
                        f"sends {sent['cavity']['envelope_diameter_mm']!r}: they must agree, and only tool_arguments change the design"]  # fmt: skip
    assert skipped == ["consistency check skipped: 'margin_report' shares no field with any section of the tool"]
    # true is never 1
    flags = {orch.TOOL_ARGUMENTS: {"seal": {"ipx7_required": True}}, "seal_report": {"ipx7_required": 1}}
    seal = {"seal": {"properties": {"ipx7_required": {"type": "boolean"}}}}
    assert orch.check_consistency([IOField(name="seal_report", type="object")], flags, seal)[0]


def test_a_tie_or_no_overlap_skips_the_comparison_and_says_so_on_the_step(world: World) -> None:
    # {"length_mm"} is a field of both handle and neck: a tie. {"notes", "score"}: no overlap.
    tie = reply({"tool_arguments": {"handle": {**DEFAULT_SPEC["handle"], "length_mm": 160}, "neck": DEFAULT_SPEC["neck"],
                                    "cavity": DEFAULT_SPEC["cavity"]},
                 "handle_parameters": {"length_mm": 999, "notes": "n"}})  # fmt: skip
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), tie)
    assert o.status == "succeeded_with_flags", o.error
    (s1,) = steps(world, run_id)
    assert s1.llm_attempts == 1  # not compared, so 999 is not a mismatch
    assert s1.warnings == [{"code": "consistency_check_skipped", "message": (
        "consistency check skipped: 'handle_parameters' shares 1 field(s) with each of the sections handle, neck; "
        "no single section matches")}]  # fmt: skip
    none = reply({"tool_arguments": {"handle": {**DEFAULT_SPEC["handle"], "length_mm": 170}, "neck": DEFAULT_SPEC["neck"],
                                     "cavity": DEFAULT_SPEC["cavity"]},
                  "handle_parameters": {"notes": "n", "score": 3}})  # fmt: skip
    run_id = world.run()
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), none)
    (s1,) = steps(world, run_id)
    assert o.status == "succeeded_with_flags" and s1.warnings == [{"code": "consistency_check_skipped", "message":
        "consistency check skipped: 'handle_parameters' shares no field with any section of the tool"}]  # fmt: skip


# ======================================================================= no change


def test_a_tool_step_with_no_effective_change_is_a_warning_not_a_failure(world: World, committed_client: TestClient) -> None:
    run_id = world.run("Make the handle 10 mm longer")
    o, fake = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), reported_and_sent({}))  # agrees, changes nothing
    assert o.status == "succeeded" and o.design_version is None and len(fake.requests) == 2  # no retry
    (s1,) = steps(world, run_id)
    assert s1.status == "succeeded" and s1.spec_changes == []
    assert [w["code"] for w in s1.warnings] == ["no_effective_change"]
    assert o.outcome["warnings"] == [{"step_id": "s1", "agent": HANDLE, **s1.warnings[0]}]
    assert o.outcome["geometry"] == "unchanged"
    shown = committed_client.get(f"/api/v1/orchestrator/runs/{run_id}").json()
    assert shown["outcome"]["warnings"][0]["code"] == "no_effective_change"
    assert shown["steps"][0]["warnings"] == [{"code": "no_effective_change", "message": s1.warnings[0]["message"]}]
    completed = next(e for e in events(world, run_id) if e.event_type == ev.RUN_STEP_COMPLETED)
    assert completed.output["warnings"][0]["code"] == "no_effective_change"


def test_no_effective_change_needs_a_base_version(world: World) -> None:
    run_id = world.run("Design a toothbrush", design=False)
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), reported_and_sent({}))
    (s1,) = steps(world, run_id)
    assert o.status == "succeeded" and s1.warnings == [] and "warnings" not in (o.outcome or {})


# ========================================================================== failures


def test_invalid_output_after_three_attempts_fails_the_step(world: World) -> None:
    run_id = world.run()
    bad = reply({"handle_parameters": {"length_mm": 160}})  # no tool_arguments
    o, fake = world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), bad, bad, bad)
    assert o.status == "failed" and run_status(world, run_id) == RunStatus.failed
    assert "step s1 (ergonomics_handle_agent) failed: the agent gave no valid output after 3 attempts" in o.error
    assert "tool_arguments" in o.error
    s1, s2 = steps(world, run_id)
    assert (s1.status, s2.status) == ("failed", "skipped") and s1.output is None
    assert len(fake.requests) == 4 and world.cad.calls == []  # the planner + 3 attempts; no tool, no export
    assert "tool_arguments" in fake.requests[2]["messages"][-1]["content"]  # the errors went back to the model
    types = [e.event_type for e in events(world, run_id)]
    assert ev.RUN_STEP_FAILED in types and ev.RUN_STEP_SKIPPED in types and ev.LLM_CALL in types
    assert len(versions_of(world, world.design_id)) == 1


def test_a_refused_tool_call_fails_the_step_with_cad_mcps_message(world: World) -> None:
    world.cad.errors["build_handle"] = CadToolError("Error executing tool build_handle: handle.wall_thickness_mm=30 is infeasible")
    run_id = world.run("Make the walls 30 mm thick")
    o, fake = world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), handle_reply(wall_thickness_mm=30))
    assert o.status == "failed" and "build_handle refused the parameters" in o.error and "is infeasible" in o.error
    s1, s2 = steps(world, run_id)
    assert (s1.status, s2.status) == ("failed", "skipped") and s1.spec_changes[0]["to"] == 30
    assert len(fake.requests) == 2  # no hidden retry with the model
    call = next(e for e in events(world, run_id) if e.event_type == ev.MCP_TOOL_CALL)
    assert call.status.value == "error" and "infeasible" in call.output["error"]
    assert [c[0] for c in world.cad.calls] == ["build_handle"]


def test_cad_mcp_unreachable_fails_the_run(world: World) -> None:
    world.cad.errors["export_step_iges"] = CadToolUnavailable("cad-mcp at http://cad-mcp:8001/mcp did not answer")
    run_id = world.run()
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply(length_mm=160))
    assert o.status == "failed" and "export_step_iges could not be called" in o.error
    assert steps(world, run_id)[0].status == "succeeded" and o.design_version is None


def test_a_failed_gate_ends_failed_validation_and_keeps_the_version(world: World) -> None:
    run_id = world.run("Set the handle wall thickness to 0.8 mm")
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply(wall_thickness_mm=0.8))
    assert o.status == "failed_validation" and o.error == WALL_FAIL
    assert run_status(world, run_id) == RunStatus.failed
    assert o.design_version == 2 and versions_of(world, world.design_id)[-1].spec["handle"]["wall_thickness_mm"] == 0.8
    (failed,) = o.outcome["validation"]["failed"]
    assert failed["rule"] == "dfm.min_wall_thickness" and failed["measured_value"] == 0.8


def test_a_plan_that_needs_agents_is_blocked(world: World) -> None:
    gap = {"capability": "Fit a Bluetooth radio module", "required_inputs": ["radio_band"],
           "required_outputs": ["bluetooth_module_pocket"], "tools_needed": ["build_radio_pocket"], "reason": "no agent"}  # fmt: skip
    agents_before = len(published(world))
    run_id = world.run("Add a Bluetooth module")
    o, fake = world.execute(run_id, plan(world, [], gaps=[gap]))
    assert o.status == "blocked" and run_status(world, run_id) == RunStatus.blocked
    assert "Fit a Bluetooth radio module" in o.error and steps(world, run_id) == []
    (hint,) = o.outcome["hint"]
    assert hint["request"]["path"] == "/api/v1/agent-factory/requests"
    assert hint["request"]["body"] == {"plan_id": str(o.plan_id), "gap_id": "g1"}
    assert len(fake.requests) == 1 and world.cad.calls == [] and len(published(world)) == agents_before
    assert ev.RUN_BLOCKED in [e.event_type for e in events(world, run_id)]


def test_a_planner_failure_fails_the_run(world: World) -> None:
    run_id = world.run()
    garbage = ollama_reply("not json")
    o, _ = world.execute(run_id, garbage, garbage, garbage)
    assert o.status == "failed" and o.error.startswith("planning failed:") and o.plan_id is None
    assert run_status(world, run_id) == RunStatus.failed


def test_a_step_whose_agent_is_no_longer_published_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = orch._Flow.plan

    def plan_then_retire(self: Any) -> Any:  # the agent is deprecated between planning and its step
        p = real(self)
        agent = agent_service.find_agent(self.s, HANDLE)
        agent_service.transition(self.s, agent, p.plan["steps"][0]["agent_version"], AgentStatus.deprecated)
        self.s.commit()
        return p

    monkeypatch.setattr(orch._Flow, "plan", plan_then_retire)
    run_id = world.run()
    o, fake = world.execute(run_id, plan(world, [("s1", HANDLE, [])]))
    assert o.status == "failed" and "is deprecated, not published; only published versions run" in o.error
    assert len(fake.requests) == 1


# =================================================================== restart and resume


def test_interrupted_run_is_marked_failed_and_resumes_reusing_finished_steps(
    world: World, committed_client: TestClient, submitted: list[uuid.UUID]
) -> None:
    run_id = world.run()
    with pytest.raises(Crash):  # the 'process' dies during s2's model call
        world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), handle_reply(length_mm=160), crash_at=3)
    with world.session() as s:
        stuck = s.get(OrchestratorRun, run_id)
        assert (stuck.status, stuck.current_step_id) == ("executing", "s2")
        s.execute(text("UPDATE orchestrator_runs SET worker_boot_id = 'previous-boot' WHERE run_id = :id"), {"id": run_id})
        s.commit()

    assert orch.recover_interrupted(world.factory) == [run_id]
    assert orch.recover_interrupted(world.factory) == []  # once only
    with world.session() as s:
        old = s.get(OrchestratorRun, run_id)
    assert old.status == "failed" and old.error == "interrupted by a backend restart during executing (step s2)"
    assert run_status(world, run_id) == RunStatus.failed
    s1, s2 = steps(world, run_id)
    assert (s1.status, s2.status) == ("succeeded", "failed") and s2.error == "interrupted by a backend restart"
    interrupted = next(e for e in events(world, run_id) if e.event_type == ev.RUN_INTERRUPTED)
    assert interrupted.inputs["step"] == "s2" and interrupted.inputs["boot_id"] == "previous-boot"

    r = committed_client.post(f"{RUNS}/{run_id}/resume")
    assert r.status_code == 202, r.text
    new_id = uuid.UUID(r.json()["run_id"])
    assert submitted == [new_id] and r.json()["resumed_from_run_id"] == str(run_id)
    again = committed_client.post(f"{RUNS}/{run_id}/resume")
    assert again.status_code == 200 and again.json()["run_id"] == str(new_id) and submitted == [new_id]

    calls_before = len(world.cad.calls)
    o, fake = world.execute(new_id, validation_reply())  # no planner call: the plan is reused
    assert o.status == "succeeded_with_flags", o.error
    assert len(fake.requests) == 1 and fake.requests[0]["format"]["required"] == ["validation_report"]
    assert [c[0] for c in world.cad.calls[calls_before:]] == ["export_step_iges"]  # s1 is not rebuilt
    n1, n2 = steps(world, new_id)
    assert n1.reused_from_step_id == s1.id and n1.status == "succeeded" and n1.output == s1.output
    assert n2.reused_from_step_id is None and n2.status == "succeeded"
    assert o.spec_changes == [{"path": "handle.length_mm", "from": 150.0, "to": 160}] and o.design_version == 2
    assert ev.RUN_RESUMED in [e.event_type for e in events(world, run_id)]
    got = committed_client.get(f"{RUNS}/{run_id}").json()
    assert got["resumed_as_run_id"] == str(new_id) and got["status"] == "failed"


def test_resume_reuses_a_version_the_interrupted_run_already_exported(world: World) -> None:
    run_id = world.run()
    o, _ = world.execute(run_id, plan(world, [("s1", HANDLE, [])]), handle_reply(length_mm=160))
    assert o.design_version == 2
    with world.session() as s:  # pretend it died after the export, before validating
        s.execute(text("UPDATE orchestrator_runs SET status = 'failed', design_id = NULL, design_version = NULL, "
                       "validation_run_id = NULL WHERE run_id = :id"), {"id": run_id})  # fmt: skip
        s.commit()
        new, created = orch.resume(s, Actor.user("operator"), run_id)
    assert created and (new.design_id, new.design_version) == (world.design_id, 2)
    calls_before = len(world.cad.calls)
    o2, fake = world.execute(new.run_id)
    assert o2.status == "succeeded_with_flags" and o2.design_version == 2 and len(fake.requests) == 0
    assert world.cad.calls[calls_before:] == [] and len(versions_of(world, world.design_id)) == 2


def test_only_failed_runs_resume(world: World, committed_client: TestClient, submitted: list[uuid.UUID]) -> None:
    run_id = world.run()
    world.execute(run_id, plan(world, [("s1", VALIDATION, [])]), validation_reply())
    r = committed_client.post(f"{RUNS}/{run_id}/resume")
    assert r.status_code == 409 and "only a failed run can be resumed" in r.json()["detail"]
    assert committed_client.post(f"{RUNS}/{uuid.uuid4()}/resume").status_code == 404


# ============================================================================== API


def test_api_start_idempotency_and_errors(world: World, committed_client: TestClient, submitted: list[uuid.UUID]) -> None:
    body = {"prompt": "Make the handle 10 mm longer", "design_id": str(world.design_id), "idempotency_key": "k-1"}
    r = committed_client.post(RUNS, json=body, headers={"X-Actor": "operator"})
    assert r.status_code == 202, r.text
    out = r.json()
    assert out["status"] == "pending" and out["run_status"] == "pending" and out["base_version"] == 1
    assert out["created_by"] == "operator" and out["trace"] == f"/api/v1/runs/{out['run_id']}/trace"
    assert submitted == [uuid.UUID(out["run_id"])]
    again = committed_client.post(RUNS, json=body)
    assert again.status_code == 200 and again.json()["run_id"] == out["run_id"] and len(submitted) == 1
    clash = committed_client.post(RUNS, json=body | {"prompt": "Something else"})
    assert clash.status_code == 409 and "k-1" in clash.json()["detail"]

    for bad, status in (
        ({"prompt": "x", "design_id": str(uuid.uuid4())}, 404),
        ({"prompt": "x", "design_id": str(world.design_id), "design_version": 9}, 404),
        ({"prompt": "x", "design_version": 1}, 422),
        ({"prompt": "   "}, 422),
        ({"prompt": ""}, 422),
        ({"prompt": "x" * 4001}, 422),
        ({"prompt": "x", "extra": 1}, 422),
        ({}, 422),
    ):
        assert committed_client.post(RUNS, json=bad).status_code == status, bad
    assert len(submitted) == 1
    assert committed_client.get(f"{RUNS}/{uuid.uuid4()}").status_code == 404

    # The existing runs API sees the same run, unchanged; the trace works with the shared id.
    assert committed_client.get(f"/api/v1/runs/{out['run_id']}").json()["status"] == "pending"
    assert committed_client.get(f"/api/v1/runs/{out['run_id']}/trace").json()["event_count"] >= 1
    listed = committed_client.get(RUNS, params={"status": "pending"}).json()
    assert [x["run_id"] for x in listed] == [out["run_id"]]
    assert committed_client.get(RUNS, params={"status": "bogus"}).status_code == 422


def test_api_shows_a_finished_run(world: World, committed_client: TestClient) -> None:
    run_id = world.run()
    world.execute(run_id, plan(world, HANDLE_THEN_VALIDATION), handle_reply(length_mm=160), validation_reply())
    got = committed_client.get(f"{RUNS}/{run_id}").json()
    assert got["status"] == "succeeded_with_flags" and got["run_status"] == "succeeded"
    assert [s["step_id"] for s in got["steps"]] == ["s1", "s2"] and got["plan"]["parallel_groups"] == [["s1"], ["s2"]]
    assert {a["kind"] for a in got["artifacts"]} == {"step", "iges"} and got["design_version"] == 2
    assert got["outcome"]["validation"]["rule_count"] == 20 and got["validation_run_id"]
    assert got["steps"][0]["spec_changes"] == [{"path": "handle.length_mm", "from": 150.0, "to": 160}]
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_the_worker_runs_a_run_once(world: World) -> None:
    run_id = world.run()
    world.execute(run_id, plan(world, [("s1", VALIDATION, [])]), validation_reply())
    client, fake = world.llm()
    assert orch.execute(run_id, factory=world.factory, llm=client, tools=world.cad) is None and fake.requests == []


# ============================================================ pieces and the database


def test_spec_diff_and_reply_checks() -> None:
    assert orch.spec_diff({"a": {"x": 1, "y": 2}}, {"a": {"x": 1.0, "y": 3}, "b": {"z": True}}) == [
        {"path": "a.y", "from": 2, "to": 3}, {"path": "b.z", "from": None, "to": True},
    ]  # fmt: skip
    sections = orch.section_schemas(next(t for t in TOOLS if t["name"] == "build_seal_groove"))
    assert list(sections) == ["seal", "handle", "head_coupling"]
    good = {name: orch.defaults_of(s) for name, s in sections.items()}
    assert orch.check_tool_arguments(sections, good) == []
    bad = copy.deepcopy(good)
    bad["seal"]["ipx7_required"] = "yes"
    bad["handle"]["length_mm"] = "150"
    del bad["head_coupling"]["socket_depth_mm"]
    bad["neck"] = {}
    bad["handle"]["colour"] = 1
    problems = orch.check_tool_arguments(sections, bad)
    assert problems == [
        "'tool_arguments.neck' is not a section of this tool",
        "'tool_arguments.seal.ipx7_required' must be true or false, got 'yes'",
        "'tool_arguments.handle.colour' is not a field of handle",
        "'tool_arguments.handle.length_mm' must be a number in mm or degrees, got '150'",
        "'tool_arguments.head_coupling.socket_depth_mm' is missing; copy the current value if it does not change",
    ]
    assert orch.check_tool_arguments(sections, None) == ["'tool_arguments' must be an object with the sections ['handle', 'head_coupling', 'seal']"]
    assert orch.default_spec(TOOLS)["seal"]["ipx7_required"] is True


def test_seed_upgrades_unedited_placeholder_instructions(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    current = seed.AgentSeed.__dict__["prompt"]
    monkeypatch.setattr(seed.AgentSeed, "prompt", property(lambda self: self.previous_prompts[0]))
    seed.run_seed(session)  # a database seeded by the earlier release
    edited = agent_service.find_agent(session, "dfm_agent")
    doc = markdown_service.get_doc_by_name(session, agent_service.prompt_doc_name("dfm_agent"))
    markdown_service.add_version(session, doc, "# dfm agent\nmy own words", "edited", "operator")
    monkeypatch.setattr(seed.AgentSeed, "prompt", current)

    report = seed.run_seed(session)
    assert sorted(report.upgraded) == sorted(
        f"{a.name} v1 -> v2 (instructions)" for a in seed.AGENTS if a.name != "dfm_agent"
    )
    for a in seed.AGENTS:
        agent = agent_service.find_agent(session, a.name)
        vers = agent_service.list_versions(session, agent)
        if a.name == "dfm_agent":
            assert [v.status for v in vers] == [AgentStatus.published]  # edited by a person: left alone
            continue
        old, new = vers
        assert (old.status, new.status) == (AgentStatus.deprecated, AgentStatus.published)
        assert new.test_result["notes"] == seed.SEED_PROMPT_UPGRADE_NOTE and new.manifest == old.manifest
        assert new.provenance == {"origin": "seed", "upgrade_of": 1, "upgrade": "instructions"}
        doc = markdown_service.get_doc(session, new.prompt_doc_id)
        assert markdown_service.get_version(session, doc, new.prompt_version).content == a.prompt
    assert not seed.run_seed(session).changed
    assert edited is not None


def test_migration_0008_downgrade_and_upgrade(engine: Engine) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from tests.conftest import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.downgrade(cfg, "0007")
    try:
        names = inspect(engine).get_table_names()
        assert "orchestrator_runs" not in names and "orchestrator_steps" not in names
    finally:
        command.upgrade(cfg, "head")
    assert {"orchestrator_runs", "orchestrator_steps"} <= set(inspect(engine).get_table_names())


def test_migration_0009_downgrade_and_upgrade(engine: Engine) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from tests.conftest import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    columns = lambda: {c["name"] for c in inspect(engine).get_columns("orchestrator_steps")}  # noqa: E731
    command.downgrade(cfg, "0008")
    try:
        assert "warnings" not in columns()
    finally:
        command.upgrade(cfg, "head")
    assert "warnings" in columns()
