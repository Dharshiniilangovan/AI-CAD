from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import seed
from app.audit import events as ev
from app.audit.actor import Actor
import uuid

from app.models.enums import AgentStatus, ItemKind, ModelTier
from app.schemas.agents import Binding
from app.services import agent_service, audit_service, markdown_service, registry_service
from app.services.errors import Conflict, NotFound
from tests.conftest import make_agent_version, make_manifest, make_published_item

RISSI = Actor.user("operator")


def events(session: Session, **kw):
    return audit_service.list_events(session, limit=500, **kw)


def types(session: Session, **kw) -> list[str]:
    return [e.event_type for e in events(session, **kw)]


# ------------------------------------------------------------------ agents


def test_publish_transition_emits_event_with_actor_and_statuses(session: Session) -> None:
    agent = agent_service.create_agent(session, "wired", actor=RISSI)
    ver = agent_service.create_version(session, agent, "# p", make_manifest(), [], actor=RISSI)
    agent_service.record_test_result(session, agent, 1, True, "all good", actor=RISSI)
    agent_service.transition(session, agent, 1, AgentStatus.testing, actor=RISSI)
    agent_service.transition(session, agent, 1, AgentStatus.published, actor=RISSI)

    t1, t2 = events(session, event_type=ev.AGENT_VERSION_TRANSITION)
    assert (t1.inputs["from_status"], t1.inputs["to_status"]) == ("draft", "testing")
    assert (t2.inputs["from_status"], t2.inputs["to_status"]) == ("testing", "published")
    assert (t2.actor_type.value, t2.actor_name) == ("user", "operator")
    assert t2.subject_type == "agent_version" and t2.subject_id == str(ver.id)
    assert t2.output["status"] == "published"
    assert t2.output["test_result"]["passed"] is True  # published: test result is recorded
    assert "test_result" not in t1.output
    assert audit_service.verify_chain(session)["ok"]


def test_rejected_publish_writes_no_event(session: Session) -> None:
    agent, ver = make_agent_version(session)
    agent_service.transition(session, agent, 1, AgentStatus.testing)
    before = types(session)
    with pytest.raises(Conflict, match="no test result"):
        agent_service.transition(session, agent, 1, AgentStatus.published)
    with pytest.raises(Conflict, match="illegal transition"):
        agent_service.transition(session, agent, 1, AgentStatus.deprecated)
    assert types(session) == before


def test_failed_rule_checks_write_no_events_for_every_service(session: Session) -> None:
    doc = markdown_service.create_doc(session, "d", content="same")
    item = registry_service.create_item(session, ItemKind.skill, "s")
    registry_service.add_version(session, item, {"instructions_md": "x"})
    registry_service.publish(session, item, 1)
    agent, ver = make_agent_version(session)
    agent_service.record_test_result(session, agent, 1, True)
    agent_service.transition(session, agent, 1, AgentStatus.testing)
    agent_service.transition(session, agent, 1, AgentStatus.published)
    before = len(events(session))

    with pytest.raises(Conflict):
        markdown_service.add_version(session, doc, "same")
    with pytest.raises(Conflict):
        markdown_service.rollback(session, doc, 1)
    with pytest.raises(Conflict):
        markdown_service.create_doc(session, "d")
    with pytest.raises(Conflict):
        registry_service.publish(session, item, 1)
    with pytest.raises(Conflict):
        registry_service.patch_version(session, item, 1, changelog="x")
    with pytest.raises(Conflict):
        registry_service.create_item(session, ItemKind.skill, "s")
    with pytest.raises(Conflict):
        agent_service.edit(session, agent, 1, manifest=make_manifest("x"))
    with pytest.raises(Conflict):
        agent_service.record_test_result(session, agent, 1, True)
    with pytest.raises(Conflict):
        agent_service.create_agent(session, agent.name)
    assert len(events(session)) == before


def test_agent_service_events(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = agent_service.create_agent(session, "full", "desc", actor=RISSI)
    ver = agent_service.create_version(
        session, agent, "# prompt v1", make_manifest("sum"), [], actor=RISSI
    )
    agent_service.edit(session, agent, 1, prompt_markdown="# prompt v2", actor=RISSI)
    agent_service.record_test_result(session, agent, 1, False, "nope", actor=RISSI)
    agent_service.reembed(session, agent, 1, actor=RISSI)

    assert types(session) == [
        ev.AGENT_CREATED,
        ev.MARKDOWN_DOC_CREATED,
        ev.MARKDOWN_VERSION_ADDED,
        ev.AGENT_VERSION_CREATED,
        ev.MARKDOWN_VERSION_ADDED,
        ev.AGENT_VERSION_PATCHED,
        ev.AGENT_VERSION_TEST_RESULT,
        ev.AGENT_VERSION_REEMBEDDED,
    ]
    assert {e.actor_name for e in events(session)} == {"operator"}
    created = events(session, event_type=ev.AGENT_VERSION_CREATED)[0]
    assert created.inputs["manifest"]["summary"] == "sum" and created.inputs["prompt_version"] == 1
    assert created.output == {"version": 1, "status": "draft", "has_embedding": True}
    patched = events(session, event_type=ev.AGENT_VERSION_PATCHED)[0]
    assert patched.inputs["prompt_version"] == 2
    assert patched.output["test_result_cleared"] is False
    tr = events(session, event_type=ev.AGENT_VERSION_TEST_RESULT)[0]
    assert tr.inputs["passed"] is False and tr.output["test_result"]["notes"] == "nope"
    # embedding vectors are never written to the audit log: no long numeric arrays anywhere
    def longest_list(x) -> int:
        if isinstance(x, list):
            return max([len(x)] + [longest_list(i) for i in x])
        if isinstance(x, dict):
            return max([0] + [longest_list(v) for v in x.values()])
        return 0

    for e in events(session):
        assert max(longest_list(e.inputs), longest_list(e.output), longest_list(e.event_metadata)) < 50
    assert events(session, event_type=ev.AGENT_VERSION_REEMBEDDED)[0].output == {
        "has_embedding": True, "dimensions": 768,
    }


def test_edit_event_notes_cleared_test_result(session: Session) -> None:
    agent, _ = make_agent_version(session)
    agent_service.record_test_result(session, agent, 1, True)
    agent_service.edit(session, agent, 1, model_tier=ModelTier.planner)
    patched = events(session, event_type=ev.AGENT_VERSION_PATCHED)[0]
    assert patched.output["test_result_cleared"] is True and patched.inputs["model_tier"] == "planner"


def test_default_actor_is_system(session: Session) -> None:
    agent_service.create_agent(session, "sys")
    e = events(session, event_type=ev.AGENT_CREATED)[0]
    assert (e.actor_type.value, e.actor_name) == ("system", "system")


def test_run_id_is_recorded_and_unknown_run_rejected(session: Session) -> None:
    from app.services import run_service

    run = run_service.create_run(session, "r")
    agent_service.create_agent(session, "in_run", run_id=run.id)
    assert events(session, run_id=run.id)[-1].event_type == ev.AGENT_CREATED
    with pytest.raises(NotFound, match="Run"):
        agent_service.create_agent(session, "bad_run", run_id=uuid.uuid4())


# ---------------------------------------------------------------- markdown


def test_markdown_events(session: Session) -> None:
    doc = markdown_service.create_doc(session, "wired-doc", content="v1 text", actor=RISSI)
    markdown_service.add_version(session, doc, "v2 text", "second", actor=RISSI)
    markdown_service.rollback(session, doc, 1, actor=RISSI)

    assert types(session) == [
        ev.MARKDOWN_DOC_CREATED, ev.MARKDOWN_VERSION_ADDED, ev.MARKDOWN_VERSION_ADDED,
        ev.MARKDOWN_ROLLBACK,
    ]
    assert {e.actor_name for e in events(session)} == {"operator"}
    added = events(session, event_type=ev.MARKDOWN_VERSION_ADDED)[1]
    assert added.subject_id == str(doc.id) and added.inputs["message"] == "second"
    assert added.inputs["content_hash"] == markdown_service.hash_content("v2 text")
    assert added.output == {"version": 2, "active_version": 2}
    rb = events(session, event_type=ev.MARKDOWN_ROLLBACK)[0]
    assert rb.inputs["from_version"] == 2 and rb.inputs["to_version"] == 1
    assert rb.output == {"active_version": 1}


# ---------------------------------------------------------------- registry


def test_registry_events(session: Session) -> None:
    item = registry_service.create_item(session, ItemKind.skill, "wired", actor=RISSI)
    registry_service.add_version(session, item, {"instructions_md": "a"}, "first", actor=RISSI)
    registry_service.patch_version(session, item, 1, changelog="edited", actor=RISSI)
    registry_service.publish(session, item, 1, actor=RISSI)
    registry_service.deprecate(session, item, 1, actor=RISSI)

    assert types(session) == [
        ev.REGISTRY_ITEM_CREATED, ev.REGISTRY_VERSION_CREATED, ev.REGISTRY_VERSION_PATCHED,
        ev.REGISTRY_VERSION_PUBLISHED, ev.REGISTRY_VERSION_DEPRECATED,
    ]
    pub = events(session, event_type=ev.REGISTRY_VERSION_PUBLISHED)[0]
    assert (pub.inputs["from_status"], pub.inputs["to_status"]) == ("draft", "published")
    dep = events(session, event_type=ev.REGISTRY_VERSION_DEPRECATED)[0]
    assert (dep.inputs["from_status"], dep.inputs["to_status"]) == ("published", "deprecated")
    assert dep.actor_name == "operator" and dep.subject_type == "registry_item_version"
    created = events(session, event_type=ev.REGISTRY_VERSION_CREATED)[0]
    assert created.inputs["spec"] == {"instructions_md": "a"} and created.inputs["changelog"] == "first"


# -------------------------------------------------------------------- seed


def test_seed_emits_system_seed_events_and_is_quiet_when_rerun(session: Session) -> None:
    seed.run_seed(session)
    evs = events(session)
    assert {(e.actor_type.value, e.actor_name) for e in evs} == {("system", "seed")}
    counts = {t: types(session).count(t) for t in set(types(session))}
    assert counts[ev.REGISTRY_ITEM_CREATED] == 3
    assert counts[ev.REGISTRY_VERSION_CREATED] == 3 and counts[ev.REGISTRY_VERSION_PUBLISHED] == 3
    assert counts[ev.AGENT_CREATED] == 6 and counts[ev.AGENT_VERSION_CREATED] == 6
    assert counts[ev.AGENT_VERSION_TEST_RESULT] == 6 and counts[ev.AGENT_VERSION_TRANSITION] == 12
    # six agent prompts and three orchestration prompts (planner, factory, duplicate judge)
    assert counts[ev.MARKDOWN_DOC_CREATED] == 9 and counts[ev.MARKDOWN_VERSION_ADDED] == 9
    published = [
        e for e in events(session, event_type=ev.AGENT_VERSION_TRANSITION)
        if e.inputs["to_status"] == "published"
    ]
    assert len(published) == 6 and all(e.output["test_result"]["passed"] for e in published)

    n = len(evs)
    seed.run_seed(session)
    assert len(events(session)) == n  # idempotent: nothing changed, nothing logged
    assert audit_service.verify_chain(session)["ok"]


# --------------------------------------------------------------------- HTTP


def test_x_actor_header_reaches_events(client: TestClient, session: Session) -> None:
    r = client.post("/api/v1/agents", json={"name": "hdr_agent"}, headers={"X-Actor": "operator"})
    assert r.status_code == 201
    aid = r.json()["id"]
    client.post(
        f"/api/v1/agents/{aid}/versions",
        json={"prompt_markdown": "# p", "manifest": {"summary": "s"}},
        headers={"X-Actor": "operator"},
    )
    client.post(f"/api/v1/agents/{aid}/versions/1/test-result", json={"passed": True}, headers={"X-Actor": "operator"})
    for to in ("testing", "published"):
        r = client.post(
            f"/api/v1/agents/{aid}/versions/1/transition", json={"to": to}, headers={"X-Actor": "operator"}
        )
        assert r.status_code == 200

    r = client.get("/api/v1/audit/events", params={"event_type": "agent.version.transition"})
    body = r.json()
    assert [(e["actor_name"], e["inputs"]["from_status"], e["inputs"]["to_status"]) for e in body] == [
        ("operator", "draft", "testing"),
        ("operator", "testing", "published"),
    ]
    assert all(e["actor_type"] == "user" for e in body)
    assert {e["actor_name"] for e in client.get("/api/v1/audit/events").json()} == {"operator"}


def test_default_http_actor_is_user_and_blank_header_too(client: TestClient) -> None:
    client.post("/api/v1/agents", json={"name": "a1"})
    client.post("/api/v1/agents", json={"name": "a2"}, headers={"X-Actor": "   "})
    actors = {e["subject_id"]: e["actor_name"] for e in client.get("/api/v1/audit/events").json()}
    assert set(actors.values()) == {"user"}
    r = client.post("/api/v1/agents", json={"name": "a3"}, headers={"X-Actor": "x" * 101})
    assert r.status_code == 422


def test_rejected_http_publish_adds_no_event(client: TestClient) -> None:
    aid = client.post("/api/v1/agents", json={"name": "rej"}).json()["id"]
    client.post(f"/api/v1/agents/{aid}/versions", json={"prompt_markdown": "p", "manifest": {"summary": "s"}})
    client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "testing"})

    def n_events() -> int:
        return len(client.get("/api/v1/audit/events", params={"limit": 500}).json())

    before = n_events()
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 409 and "no test result" in r.json()["detail"]
    assert n_events() == before
    assert client.get("/api/v1/audit/events", params={"event_type": "agent.version.transition", "limit": 500}).json()[-1]["inputs"]["to_status"] == "testing"


def test_http_bindings_failure_adds_no_event(client: TestClient, session: Session) -> None:
    make_published_item(session, ItemKind.skill, "ok_skill")
    aid = client.post("/api/v1/agents", json={"name": "bind"}).json()["id"]
    body = {
        "prompt_markdown": "p",
        "manifest": {"summary": "s"},
        "bindings": [{"kind": "skill", "name": "missing", "version": 1}],
    }
    client.post(f"/api/v1/agents/{aid}/versions", json=body)
    client.post(f"/api/v1/agents/{aid}/versions/1/test-result", json={"passed": True})
    client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "testing"})
    n = len(client.get("/api/v1/audit/events", params={"limit": 500}).json())
    assert client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"}).status_code == 409
    assert len(client.get("/api/v1/audit/events", params={"limit": 500}).json()) == n
