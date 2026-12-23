"""The planner service and its endpoints against Postgres, with a scripted model.

Embeddings are the deterministic bag-of-words fake: a gap worded like a manifest is similar to it,
a gap made of words no manifest has scores 0."""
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
from app.models.enums import AgentStatus, RunStatus
from app.models.markdown import MarkdownVersion
from app.models.plan import Plan
from app.schemas.plans import GapDraft
from app.services import (
    agent_service,
    audit_service,
    design_service,
    embedding_service,
    graph_service,
    markdown_service,
    planner_service,
    run_service,
)
from app.services.errors import BadGateway, Conflict, NotFound, Unavailable
from app.schemas.designs import IngestIn
from tests.conftest import (
    FakeStorage, make_agent_version, make_llm, ollama_reply, publish_agent_version,
)  # fmt: skip
from tests.graph_helpers import build, export_body, seed_design, variant
from tests.test_planner_unit import draft_dict, gap, step

HANDLE, HEAD, CAVITY, SEAL, DFM, VALIDATION = (a.name for a in seed.AGENTS)
NAMES = [a.name for a in seed.AGENTS]
PLANS = "/api/v1/plans"
ME = Actor.user("operator")
WINGS = gap("Grow wings", required_inputs=["wingspan"], required_outputs=["feathers"], tools_needed=["flapper"])
# The seal agent's manifest, reported as if nobody did it.
_SEAL = next(a.manifest for a in seed.AGENTS if a.name == SEAL)
SEALING = gap(
    _SEAL.summary,
    required_inputs=[f.name for f in _SEAL.inputs],
    required_outputs=[f.name for f in _SEAL.outputs],
    tools_needed=_SEAL.tools + _SEAL.skills + _SEAL.tags,
)
SIMPLE = [step("s1", HANDLE)]


def reply(steps: list[dict[str, Any]], gaps: Any = None, **changes: Any) -> dict[str, Any]:
    return ollama_reply(json.dumps(draft_dict(steps, gaps, names=NAMES, **changes)))


@pytest.fixture
def seeded(session: Session) -> Session:
    seed.run_seed(session)
    return session


@pytest.fixture
def use_llm(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make the endpoint's model answer with these replies; returns the recorded requests."""

    def use(*replies: Any) -> Any:
        client, fake = make_llm(*replies)
        monkeypatch.setattr(planner_service, "get_llm_client", lambda: client)
        return fake

    return use


def plan(session: Session, *replies: Any, prompt: str = "Make it 160 mm long", **kw: Any) -> Plan:
    client, _ = make_llm(*replies)
    return planner_service.create_plan(session, prompt, ME, llm=client, **kw)


def plan_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Plan))


def events(session: Session, event_type: str) -> list[Any]:
    return audit_service.list_events(session, event_type=event_type, limit=500)


def ingest(session: Session, storage: FakeStorage, data: dict[str, Any], **kw: Any) -> Any:
    body = export_body(storage, data, **kw)
    return design_service.ingest_export(session, IngestIn.model_validate(body), Actor.system("cad-mcp")).version


# ------------------------------------------------------------------ valid plans


def test_valid_plan_is_stored_and_audited(seeded: Session) -> None:
    steps = [step("s1", HANDLE), step("s2", HEAD, ["s1"]), step("s3", CAVITY, ["s1", "s1"]), step("s4", DFM, ["s1", "s2", "s3"])]
    p = plan(seeded, reply(steps))
    doc = p.plan
    assert (p.status, p.attempts, p.model, p.prompt_doc_version, p.created_by) == ("ready", 1, "qwen3:8b", 1, "operator")
    assert doc["parallel_groups"] == [["s1"], ["s2", "s3"], ["s4"]]
    assert doc["steps"][2]["depends_on"] == ["s1"]  # repeated ids are folded
    assert {s["agent_name"] for s in doc["skipped_agents"]} == {SEAL, VALIDATION}
    assert doc["requires_validation"] is True and doc["gaps"] == [] and doc["design_context"] is None
    assert doc["request"] == {"prompt": "Make it 160 mm long", "design_id": None, "version": None}

    trace = audit_service.build_trace(audit_service.list_events(seeded, run_id=p.run_id))
    (root,) = trace
    (requested,) = root["children"]
    assert root["event_type"] == "run.created" and requested["event_type"] == ev.PLAN_REQUESTED
    assert requested["inputs"]["prompt_doc_version"] == 1
    assert [c["event_type"] for c in requested["children"]] == [ev.PLAN_CANDIDATES, ev.LLM_CALL, ev.PLAN_CREATED]
    candidates, call, created = requested["children"]
    assert {c["agent_name"] for c in candidates["output"]["candidates"]} == set(NAMES)
    assert call["inputs"]["think"] is False and call["inputs"]["num_ctx"] == 12288
    assert created["output"]["steps"] == [HANDLE, HEAD, CAVITY, DFM] and created["output"]["status"] == "ready"
    assert f"1. work of {HANDLE} -> {HANDLE}: its outputs" in created["reasoning"]
    assert requested["actor"]["name"] == "operator" and created["actor"] == {"type": "agent", "name": "planner"}
    # The run stays open for whoever executes the plan.
    assert run_service.get_run(seeded, p.run_id).status == RunStatus.pending
    assert audit_service.verify_chain(seeded)["ok"]


def test_an_existing_run_is_used_unless_it_is_finished(seeded: Session) -> None:
    run = run_service.create_run(seeded, "outer")
    assert plan(seeded, reply(SIMPLE), run_id=run.id).run_id == run.id
    run_service.finish_run(seeded, run.id, RunStatus.succeeded)
    with pytest.raises(Conflict, match="already succeeded"):
        plan(seeded, reply(SIMPLE), run_id=run.id)
    with pytest.raises(NotFound):
        plan(seeded, reply(SIMPLE), run_id=uuid.uuid4())


def test_invalid_reply_is_sent_back_and_corrected(seeded: Session) -> None:
    client, fake = make_llm(reply([step("s1", "ghost_agent")]), reply(SIMPLE))
    p = planner_service.create_plan(seeded, "x", ME, llm=client)
    assert p.attempts == 2 and [s["agent_name"] for s in p.plan["steps"]] == [HANDLE]
    assert "agent 'ghost_agent' does not exist" in fake.requests[1]["messages"][-1]["content"]
    (call,) = events(seeded, ev.LLM_CALL)  # one event for the whole exchange
    assert [a["ok"] for a in call.event_metadata["attempt_log"]] == [False, True]


# --------------------------------------------------------------------- failures


BAD_REPLIES = {
    "unknown agent": reply([step("s1", "ghost_agent")]),
    "duplicate agent": reply([step("s1", HANDLE), step("s2", HANDLE)]),
    "cycle": reply([step("s1", HANDLE, ["s2"]), step("s2", HEAD, ["s1"])]),
    "wrong version": reply([step("s1", HANDLE, version=3)]),
    "no skip reasons": reply(SIMPLE, skipped_agents=[]),
    "blank skip reason": reply(SIMPLE, skipped_agents=[{"agent_name": HEAD, "reason": " "}]),
    "nothing at all": reply([]),
    "no JSON": ollama_reply("I would pick the handle agent"),
}


@pytest.mark.parametrize("bad", BAD_REPLIES.values(), ids=BAD_REPLIES.keys())
def test_retries_exhausted(seeded: Session, bad: dict[str, Any]) -> None:
    with pytest.raises(BadGateway, match="gave no valid plan.*after 3 attempt"):
        plan(seeded, bad, bad, bad)
    assert plan_count(seeded) == 0  # and no default plan in its place
    (failed,) = events(seeded, ev.PLAN_FAILED)
    assert failed.status.value == "error" and "3 attempt" in failed.output["error"]
    assert events(seeded, ev.LLM_CALL)[0].status.value == "error" and not events(seeded, ev.PLAN_CREATED)
    assert run_service.get_run(seeded, failed.run_id).status == RunStatus.failed


def test_failures_over_http(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(*[BAD_REPLIES["unknown agent"]] * 3)
    r = client.post(PLANS, json={"prompt": "x"})
    assert r.status_code == 502 and "'ghost_agent' does not exist" in r.json()["detail"]

    use_llm(httpx.ReadTimeout("slow"))
    r = client.post(PLANS, json={"prompt": "x"})
    assert r.status_code == 503 and "did not answer within the timeout" in r.json()["detail"]
    assert len(events(seeded, ev.PLAN_FAILED)) == 2 and client.get(PLANS).json() == []


def test_embedding_service_down(
    client: TestClient, seeded: Session, use_llm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = embedding_service.embed_text
    fake = use_llm(reply(SIMPLE))
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    assert client.post(PLANS, json={"prompt": "x"}).status_code == 503
    assert fake.requests == [] and len(events(seeded, ev.PLAN_FAILED)) == 1

    # Down only when the gap is checked: the model's answer is still in the audit trail.
    use_llm(reply([], [WINGS]))
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None if "wings" in t else real(t))
    assert client.post(PLANS, json={"prompt": "x"}).status_code == 503
    assert len(events(seeded, ev.PLAN_FAILED)) == 2 and len(events(seeded, ev.LLM_CALL)) == 1
    assert plan_count(seeded) == 0


def test_missing_prompt_document(client: TestClient, session: Session, use_llm: Any) -> None:
    use_llm(reply(SIMPLE))
    r = client.post(PLANS, json={"prompt": "x"})
    assert r.status_code == 503 and "python -m app.seed" in r.json()["detail"]
    assert client.get("/api/v1/runs").json() == []


# ------------------------------------------------------------------- shortlist


def test_shortlist_is_published_agents_once_each_at_their_highest_version(seeded: Session) -> None:
    make_agent_version(seeded, "draft_agent", "Sizes the handle length and grip")
    agent, v1 = make_agent_version(seeded, "twice_agent", "Sizes the handle length")
    publish_agent_version(seeded, agent, v1)
    _, v2 = make_agent_version(seeded, "twice_agent", "Sizes the handle length and more")
    publish_agent_version(seeded, agent, v2)
    make_agent_version(seeded, "twice_agent", "Sizes the handle length, draft")  # v3 stays a draft
    old, ver = make_agent_version(seeded, "old_agent", "Sizes the handle length")
    publish_agent_version(seeded, old, ver)
    agent_service.transition(seeded, old, 1, AgentStatus.deprecated)

    found = planner_service.shortlist(seeded, "Sizes the handle length", 10)
    assert sorted(c.name for c in found) == sorted([*NAMES, "twice_agent"])
    assert next(c for c in found if c.name == "twice_agent").version == 2
    assert [c.similarity for c in found] == sorted((c.similarity for c in found), reverse=True)
    assert len(planner_service.shortlist(seeded, "Sizes the handle length", 3)) == 3
    # The public search still returns every published version.
    assert [a.name for _, a, _ in agent_service.search(seeded, "Sizes the handle length", 10)].count("twice_agent") == 2


def test_a_draft_agent_in_the_reply_is_refused(seeded: Session) -> None:
    make_agent_version(seeded, "draft_agent")
    bad = reply([step("s1", "draft_agent")])
    with pytest.raises(BadGateway, match="'draft_agent' is not published"):
        plan(seeded, bad, bad, bad)


def test_published_agents_without_an_embedding_are_named(seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:
        m.setattr(embedding_service, "embed_text", lambda t: None)
        publish_agent_version(seeded, *make_agent_version(seeded, "blind_agent"))
    p = plan(seeded, reply(SIMPLE))
    assert any("no embedding" in n and "blind_agent" in n for n in p.plan["notes"])
    assert events(seeded, ev.PLAN_CANDIDATES)[0].output["not_searchable"] == ["blind_agent"]


# ------------------------------------------------------------------------ gaps


def test_confirmed_gap(seeded: Session) -> None:
    p = plan(seeded, reply([], [WINGS]))
    (g,) = p.plan["gaps"]
    assert p.status == p.plan["status"] == "needs_agents" and p.attempts == 1 and p.plan["steps"] == []
    assert (g["gap_id"], g["verdict"]) == ("g1", "confirmed") and g["closest_existing"]["similarity"] < 0.73
    assert g["required_inputs"] == ["wingspan"] and g["tools_needed"] == ["flapper"]
    out = events(seeded, ev.PLAN_CREATED)[0].output
    assert out["confirmed_gap_count"] == 1 and out["gaps"][0]["capability"] == "Grow wings"


def test_covered_gap_goes_back_to_the_model(seeded: Session) -> None:
    client, fake = make_llm(reply(SIMPLE, [SEALING]), reply([*SIMPLE, step("s2", SEAL, ["s1"])]))
    p = planner_service.create_plan(seeded, "x", ME, llm=client)
    assert p.attempts == 2 and p.status == "ready" and p.plan["gaps"] == []
    assert f"looks covered by the published agent '{SEAL}'" in fake.requests[1]["messages"][-1]["content"]


def test_covered_gap_that_stays_is_kept_with_a_warning(seeded: Session) -> None:
    p = plan(seeded, *[reply(SIMPLE, [SEALING])] * 3)
    (g,) = p.plan["gaps"]
    assert p.attempts == 3 and p.status == "ready"
    assert g["verdict"] == "likely_covered" and g["closest_existing"]["agent_name"] == SEAL
    assert any(n.startswith("Warning: gap g1") and SEAL in n for n in p.plan["notes"])

    p = plan(seeded, *[reply(SIMPLE, [SEALING, WINGS])] * 3)  # one real gap is enough
    assert [g["verdict"] for g in p.plan["gaps"]] == ["likely_covered", "confirmed"]
    assert p.status == "needs_agents"


def test_covered_gap_whose_agent_is_already_a_step_is_not_sent_back(seeded: Session) -> None:
    p = plan(seeded, reply([step("s1", SEAL)], [SEALING]))
    assert p.attempts == 1 and p.plan["gaps"][0]["verdict"] == "likely_covered" and p.status == "ready"


def test_only_covered_gaps_and_no_step_is_not_a_plan(seeded: Session) -> None:
    with pytest.raises(BadGateway, match="look able to cover every gap"):
        plan(seeded, *[reply([], [SEALING])] * 3)


@pytest.mark.parametrize("score,verdict", [(0.7299, "confirmed"), (0.73, "likely_covered"), (0.9, "likely_covered")])
def test_threshold_is_inclusive(score: float, verdict: str, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = type("A", (), {"name": "near_agent"})
    monkeypatch.setattr(agent_service, "search", lambda *a, **kw: [(None, agent, score)])
    found = planner_service.verify_gap(None, GapDraft.model_validate(WINGS), "g1", 0.73)  # type: ignore[arg-type]
    assert found.verdict == verdict and found.closest_existing.similarity == score
    monkeypatch.setattr(agent_service, "search", lambda *a, **kw: [])
    empty = planner_service.verify_gap(None, GapDraft.model_validate(WINGS), "g1", 0.73)  # type: ignore[arg-type]
    assert empty.verdict == "confirmed" and empty.closest_existing is None


def test_empty_registry_is_all_gaps(session: Session) -> None:
    seed._seed_orchestration_doc(session, planner_service.PROMPT_DOC, seed.PLANNER_PROMPT_FILE)
    client, _ = make_llm(ollama_reply(json.dumps(draft_dict([], [WINGS], names=[]))))
    p = planner_service.create_plan(session, "x", ME, llm=client)
    assert p.status == "needs_agents" and p.plan["gaps"][0]["closest_existing"] is None


# -------------------------------------------------------------- existing design


def test_plan_on_an_existing_design(
    client: TestClient, seeded: Session, use_llm: Any, fake_storage: FakeStorage
) -> None:
    v1 = ingest(seeded, fake_storage, variant(wall=1.6), name="demo")
    ingest(seeded, fake_storage, variant(wall=2.2), design_id=v1.design_id, parent_version=1)
    d = str(v1.design_id)

    fake = use_llm(reply(SIMPLE))
    r = client.post(PLANS, json={"prompt": "Thicker wall", "design_id": d, "version": 1})
    assert r.status_code == 201, r.text
    body = r.json()
    sent = fake.requests[0]["messages"][1]["content"]
    assert "'demo' version 1" in sent and "wall_thickness_mm=1.6" in sent
    context = body["plan"]["design_context"]
    assert context["source"] == "postgres"  # this version was never built in the graph
    assert all(f"- {line}" in sent for line in context["summary"]) and len(context["summary"]) == 9
    (requested,) = events(seeded, ev.PLAN_REQUESTED)
    assert requested.inputs["design_context"] == context and requested.inputs["design_id"] == d
    assert (body["design_id"], body["version"]) == (d, 1)

    fake = use_llm(reply(SIMPLE))  # no version: the latest
    body = client.post(PLANS, json={"prompt": "Thicker wall", "design_id": d}).json()
    assert body["version"] == 2 and "wall_thickness_mm=2.2" in fake.requests[0]["messages"][1]["content"]
    assert len(client.get(PLANS, params={"design_id": d}).json()) == 2
    assert client.get(PLANS, params={"design_id": str(uuid.uuid4())}).json() == []


def test_design_falls_back_to_postgres_when_neo4j_is_down(
    seeded: Session, fake_storage: FakeStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = ingest(seeded, fake_storage, variant())

    def down(*_: Any) -> Any:
        raise Unavailable("Neo4j is unreachable")

    monkeypatch.setattr(graph_service, "features", down)
    assert planner_service.load_design(seeded, v.design_id, 1).source == "postgres"
    monkeypatch.setattr(graph_service, "features", lambda *_: [{"name": "handle", "type": "handle", "parameters": {"a": 1}}])
    found = planner_service.load_design(seeded, v.design_id, 1)
    assert found.source == "graph" and found.summary == ["handle: a=1"]


@pytest.mark.neo4j
def test_graph_and_postgres_give_the_same_summary(
    engine: Engine, neo4j_driver: Any, clean_designs: None, fake_storage: FakeStorage, graph_ids: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    d = seed_design(engine, fake_storage, [variant()])
    graph_ids.append(str(d))
    build(engine, neo4j_driver, d, 1)
    with Session(engine) as s:
        graph = planner_service.load_design(s, d, 1, neo4j_driver)
        monkeypatch.setattr(graph_service, "features", lambda *_: (_ for _ in ()).throw(Unavailable("down")))
        stored = planner_service.load_design(s, d, 1, neo4j_driver)
    assert (graph.source, stored.source) == ("graph", "postgres")

    def numbers(lines: list[str]) -> list[str]:  # the graph may return 150.0 where JSON has 150
        return [line.replace(".0,", ",").removesuffix(".0") for line in lines]

    assert numbers(graph.summary) == numbers(stored.summary)


# --------------------------------------------------------------------- endpoints


def test_bad_requests_create_nothing(client: TestClient, seeded: Session, use_llm: Any) -> None:
    fake = use_llm()
    design = str(uuid.uuid4())
    for body, status in (
        ({"prompt": ""}, 422),
        ({"prompt": "   "}, 422),
        ({"prompt": "x" * 4001}, 422),
        ({}, 422),
        ({"prompt": "x", "version": 1}, 422),
        ({"prompt": "x", "design_id": design, "version": 0}, 422),
        ({"prompt": "x", "design_id": design}, 404),
        ({"prompt": "x", "design_id": design, "version": 1}, 404),
    ):
        r = client.post(PLANS, json=body)
        assert r.status_code == status, (body, r.text)
    assert plan_count(seeded) == 0 and fake.requests == [] and client.get("/api/v1/runs").json() == []


def test_unknown_version_of_a_known_design(
    client: TestClient, seeded: Session, use_llm: Any, fake_storage: FakeStorage
) -> None:
    use_llm()
    d = str(ingest(seeded, fake_storage, variant()).design_id)
    r = client.post(PLANS, json={"prompt": "x", "design_id": d, "version": 7})
    assert r.status_code == 404 and "no version 7" in r.json()["detail"] and plan_count(seeded) == 0


def test_odd_characters_are_stored_safely(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(reply(SIMPLE, notes=["a\x00b", " "]), reply(SIMPLE))
    r = client.post(PLANS, json={"prompt": "nul \x00 here"})
    assert r.status_code == 201 and r.json()["plan"]["notes"] == ["a\\u0000b"]
    r = client.post(PLANS, content='{"prompt": "\\ud800"}', headers={"Content-Type": "application/json"})
    assert r.status_code == 201 and r.json()["prompt"] == "?"


def test_read_endpoints_and_insert_only(client: TestClient, seeded: Session, use_llm: Any) -> None:
    use_llm(reply(SIMPLE), reply([], [WINGS]))
    first = client.post(PLANS, json={"prompt": "one"}).json()
    second = client.post(PLANS, json={"prompt": "two"}).json()
    assert [p["id"] for p in client.get(PLANS).json()] == [second["id"], first["id"]]
    assert [p["id"] for p in client.get(PLANS, params={"limit": 1}).json()] == [second["id"]]
    url = f"{PLANS}/{first['id']}"
    assert client.get(url).json() == first  # planning again left it alone
    for method in ("put", "patch", "delete"):
        assert getattr(client, method)(url).status_code == 405
    assert client.get(f"{PLANS}/{uuid.uuid4()}").status_code == 404
    assert client.get(PLANS, params={"limit": 0}).status_code == 422


# ------------------------------------------------------------- the prompt document


def test_seeding_twice_keeps_one_prompt_version_and_never_overwrites_edits(
    client: TestClient, session: Session, use_llm: Any
) -> None:
    assert seed.run_seed(session).created["docs"] == [name for name, _ in seed.ORCHESTRATION_DOCS]
    assert seed.ORCHESTRATION_DOCS[0][0] == planner_service.PROMPT_DOC
    assert not seed.run_seed(session).changed
    doc = markdown_service.get_doc_by_name(session, planner_service.PROMPT_DOC)
    versions = f"/api/v1/context/docs/{doc.id}/versions"
    assert [v["version"] for v in client.get(versions).json()] == [1] and doc.kind.value == "orchestration"

    assert client.post(versions, json={"content": "# My planner"}).status_code == 201
    assert not seed.run_seed(session).changed
    fake = use_llm(reply(SIMPLE), reply(SIMPLE))
    assert client.post(PLANS, json={"prompt": "x"}).json()["prompt_doc_version"] == 2
    assert fake.requests[0]["messages"][0]["content"] == "# My planner"

    client.post(f"/api/v1/context/docs/{doc.id}/rollback", json={"to_version": 1})
    assert client.post(PLANS, json={"prompt": "x"}).json()["prompt_doc_version"] == 1
    assert fake.requests[1]["messages"][0]["content"] == seed.PLANNER_PROMPT_FILE.read_text()
    assert session.scalar(select(func.count()).where(MarkdownVersion.doc_id == doc.id)) == 2


# --------------------------------------------------------------- real transactions


@pytest.fixture
def committed_seed(engine: Engine, clean_audit: None) -> Iterator[sessionmaker[Session]]:
    """The seed data, really committed; removed again afterwards."""

    def wipe() -> None:
        with engine.begin() as conn:
            for table in (
                "agent_versions", "agents", "registry_item_versions", "registry_items",
                "markdown_versions", "markdown_docs",
            ):  # fmt: skip
                conn.execute(text(f"DELETE FROM {table}"))

    wipe()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        seed.run_seed(s)
        s.commit()
    yield factory
    wipe()


def test_audit_lock_is_free_and_events_are_visible_during_the_model_call(
    committed_seed: sessionmaker[Session], committed_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, fake = make_llm(reply([step("s1", "ghost_agent")]), reply(SIMPLE))
    seen: list[list[str]] = []
    original = client._post

    def post(payload: dict[str, Any], **kw: Any) -> dict[str, Any]:
        with committed_seed() as other:
            seen.append([e.event_type for e in audit_service.list_events(other, event_type=None, limit=500)][-3:])
        audit_service.record_committed("test.other_writer", session_factory=committed_seed, lock_timeout_ms=500)
        return original(payload, **kw)

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(planner_service, "get_llm_client", lambda: client)
    r = committed_client.post(PLANS, json={"prompt": "x"})
    assert r.status_code == 201, r.text
    assert len(fake.requests) == 2 and seen[0] == ["run.created", ev.PLAN_REQUESTED, ev.PLAN_CANDIDATES]
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True
    assert committed_client.get(f"{PLANS}/{r.json()['id']}").status_code == 200


def test_a_failed_plan_is_recorded_although_the_request_fails(
    committed_seed: sessionmaker[Session], committed_client: TestClient, use_llm: Any
) -> None:
    use_llm(httpx.ConnectError("refused"))
    assert committed_client.post(PLANS, json={"prompt": "x"}).status_code == 503
    (run,) = committed_client.get("/api/v1/runs").json()
    assert run["status"] == "failed" and "Could not reach Ollama" in run["summary"]["error"]
    trace = committed_client.get(f"/api/v1/runs/{run['id']}/trace").json()
    requested = trace["roots"][0]["children"][0]
    assert [c["event_type"] for c in requested["children"]] == [ev.PLAN_CANDIDATES, ev.LLM_CALL, ev.PLAN_FAILED]
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True


def test_migration_0006_downgrade_and_upgrade(engine: Engine) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from tests.conftest import BACKEND_DIR

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.downgrade(cfg, "0005")
    try:
        assert "plans" not in inspect(engine).get_table_names()
    finally:
        command.upgrade(cfg, "head")
    assert "plans" in inspect(engine).get_table_names()
