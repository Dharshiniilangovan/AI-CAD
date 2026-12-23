from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.enums import AgentStatus, DocKind, ItemKind
from app.schemas.agents import Binding
from app.services import agent_service as svc
from app.services import embedding_service, markdown_service, registry_service
from app.services.errors import Conflict, NotFound, Unavailable
from tests.conftest import make_agent_version, make_manifest, make_published_item, publish_agent_version

SKILL_BINDING = Binding(kind=ItemKind.skill, name="sk", version=1)


# ------------------------------------------------------- versions and prompts


def test_version_auto_increment_and_prompt_pinning(session: Session) -> None:
    agent = svc.create_agent(session, "pin_agent")
    v1 = svc.create_version(session, agent, "# prompt A", make_manifest(), [])
    v2 = svc.create_version(session, agent, "# prompt B", make_manifest(), [])
    assert (v1.version, v2.version) == (1, 2)
    assert (v1.prompt_version, v2.prompt_version) == (1, 2)
    assert v1.prompt_doc_id == v2.prompt_doc_id

    doc = markdown_service.get_doc_by_name(session, "agent/pin_agent/prompt")
    assert doc is not None and doc.kind == DocKind.agent_prompt and doc.active_version == 2
    # v1 stays pinned to its prompt even though newer prompt versions exist
    assert markdown_service.get_version(session, doc, v1.prompt_version).content == "# prompt A"
    assert v1.status == AgentStatus.draft
    assert v1.provenance == {"origin": "human"}


def test_identical_prompt_reuses_markdown_version(session: Session) -> None:
    agent = svc.create_agent(session, "same_prompt")
    v1 = svc.create_version(session, agent, "# same", make_manifest(), [])
    v2 = svc.create_version(session, agent, "# same", make_manifest(), [])
    assert v1.prompt_version == v2.prompt_version == 1
    doc = markdown_service.get_doc_by_name(session, "agent/same_prompt/prompt")
    assert len(markdown_service.list_versions(session, doc)) == 1


def test_duplicate_agent_name_409(session: Session) -> None:
    svc.create_agent(session, "dup")
    with pytest.raises(Conflict, match="already exists"):
        svc.create_agent(session, "dup")


def test_embedding_computed_on_create_and_missing_when_ollama_down(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ver = make_agent_version(session, "emb1")
    assert ver.has_embedding and len(ver.manifest_embedding) == 768

    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    agent, ver2 = make_agent_version(session, "emb1")
    assert ver2.version == 2 and not ver2.has_embedding  # created anyway, never crashes
    with pytest.raises(Unavailable, match="Ollama"):
        svc.reembed(session, agent, 2)


def test_reembed_fills_missing_embedding(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.conftest import fake_embed

    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    agent, ver = make_agent_version(session, "emb2")
    assert not ver.has_embedding
    monkeypatch.setattr(embedding_service, "embed_text", fake_embed)
    assert svc.reembed(session, agent, 1).has_embedding


# ------------------------------------------------------------- lifecycle


def test_publish_without_test_result_is_409(session: Session) -> None:
    agent, ver = make_agent_version(session)
    svc.transition(session, agent, ver.version, AgentStatus.testing)
    with pytest.raises(Conflict, match="no test result recorded"):
        svc.transition(session, agent, ver.version, AgentStatus.published)
    assert ver.status == AgentStatus.testing


def test_publish_with_failing_test_result_is_409(session: Session) -> None:
    agent, ver = make_agent_version(session)
    svc.record_test_result(session, agent, 1, False, "broke")
    svc.transition(session, agent, 1, AgentStatus.testing)
    with pytest.raises(Conflict, match="not passing"):
        svc.transition(session, agent, 1, AgentStatus.published)


def test_draft_to_published_reports_illegal_transition_and_missing_result(session: Session) -> None:
    agent, ver = make_agent_version(session)
    with pytest.raises(Conflict) as exc:
        svc.transition(session, agent, 1, AgentStatus.published)
    msg = str(exc.value)
    assert "illegal transition draft -> published" in msg and "no test result" in msg


def test_publish_with_unpublished_bindings_is_409(session: Session) -> None:
    # 'sk' exists only as a draft; 'ghost' does not exist; 'v2only' has no v2
    item = registry_service.create_item(session, ItemKind.skill, "sk")
    registry_service.add_version(session, item, {"instructions_md": "x"})
    make_published_item(session, ItemKind.skill, "v2only")
    bindings = [
        SKILL_BINDING,
        Binding(kind=ItemKind.skill, name="ghost", version=1),
        Binding(kind=ItemKind.skill, name="v2only", version=2),
    ]
    agent, ver = make_agent_version(session, bindings=bindings)
    publish_prereqs(session, agent, ver)
    with pytest.raises(Conflict) as exc:
        svc.transition(session, agent, 1, AgentStatus.published)
    msg = str(exc.value)
    assert "skill 'sk' v1" in msg and "skill 'ghost' v1" in msg and "skill 'v2only' v2" in msg
    assert ver.status == AgentStatus.testing

    # publishing the draft binding unblocks only that one
    registry_service.publish(session, item, 1)
    with pytest.raises(Conflict) as exc2:
        svc.transition(session, agent, 1, AgentStatus.published)
    assert "skill 'sk' v1" not in str(exc2.value) and "ghost" in str(exc2.value)


def publish_prereqs(session: Session, agent, ver) -> None:
    svc.record_test_result(session, agent, ver.version, True, "ok")
    svc.transition(session, agent, ver.version, AgentStatus.testing)


def test_publish_success_sets_published_at(session: Session) -> None:
    make_published_item(session, ItemKind.skill, "sk")
    agent, ver = make_agent_version(session, bindings=[SKILL_BINDING])
    publish_agent_version(session, agent, ver)
    assert ver.status == AgentStatus.published and ver.published_at is not None


def test_edit_published_version_is_409(session: Session) -> None:
    agent, ver = make_agent_version(session)
    publish_agent_version(session, agent, ver)
    with pytest.raises(Conflict, match="published; only draft or testing"):
        svc.edit(session, agent, 1, manifest=make_manifest("changed"))
    with pytest.raises(Conflict, match="Cannot record a test result"):
        svc.record_test_result(session, agent, 1, True)
    assert ver.manifest["summary"] == "Does a thing"


def test_edit_draft_or_testing_clears_test_result_and_reembeds(session: Session) -> None:
    agent, ver = make_agent_version(session)
    before = list(ver.manifest_embedding)
    svc.record_test_result(session, agent, 1, True, "ok")
    svc.transition(session, agent, 1, AgentStatus.testing)
    svc.edit(session, agent, 1, manifest=make_manifest("completely different words here"))
    assert ver.test_result is None
    assert list(ver.manifest_embedding) != before
    # the cleared result re-blocks publishing: no silent bypass of the test gate
    with pytest.raises(Conflict, match="no test result"):
        svc.transition(session, agent, 1, AgentStatus.published)


def test_edit_prompt_adds_markdown_version_and_repins(session: Session) -> None:
    agent, ver = make_agent_version(session, prompt="# one")
    svc.edit(session, agent, 1, prompt_markdown="# two")
    doc = markdown_service.get_doc_by_name(session, "agent/agent_x/prompt")
    assert ver.prompt_version == 2 and doc.active_version == 2
    assert markdown_service.get_version(session, doc, 1).content == "# one"


def test_deprecate_and_terminal_state(session: Session) -> None:
    agent, ver = make_agent_version(session)
    publish_agent_version(session, agent, ver)
    svc.transition(session, agent, 1, AgentStatus.deprecated)
    assert ver.status == AgentStatus.deprecated and ver.deprecated_at is not None
    for target in AgentStatus:
        with pytest.raises(Conflict, match="deprecated and cannot be transitioned"):
            svc.transition(session, agent, 1, target)


@pytest.mark.parametrize(
    "start,target",
    [
        (AgentStatus.draft, AgentStatus.deprecated),
        (AgentStatus.draft, AgentStatus.draft),
        (AgentStatus.testing, AgentStatus.deprecated),
        (AgentStatus.published, AgentStatus.testing),
        (AgentStatus.published, AgentStatus.draft),
    ],
)
def test_illegal_transitions_409(session: Session, start: AgentStatus, target: AgentStatus) -> None:
    agent, ver = make_agent_version(session)
    if start != AgentStatus.draft:
        svc.record_test_result(session, agent, 1, True)
        svc.transition(session, agent, 1, AgentStatus.testing)
    if start == AgentStatus.published:
        svc.transition(session, agent, 1, AgentStatus.published)
    with pytest.raises(Conflict, match="illegal transition"):
        svc.transition(session, agent, 1, target)


def test_testing_back_to_draft_allowed(session: Session) -> None:
    agent, ver = make_agent_version(session)
    svc.transition(session, agent, 1, AgentStatus.testing)
    svc.transition(session, agent, 1, AgentStatus.draft)
    assert ver.status == AgentStatus.draft


def test_duplicate_bindings_rejected(session: Session) -> None:
    agent = svc.create_agent(session, "dupb")
    with pytest.raises(Conflict, match="Duplicate binding"):
        svc.create_version(session, agent, "# p", make_manifest(), [SKILL_BINDING, SKILL_BINDING])


def test_unknown_version_404(session: Session) -> None:
    agent, _ = make_agent_version(session)
    with pytest.raises(NotFound, match="Version 5"):
        svc.get_version(session, agent, 5)


def test_list_agents_status_filter(session: Session) -> None:
    a1, v1 = make_agent_version(session, "pub_agent")
    publish_agent_version(session, a1, v1)
    make_agent_version(session, "draft_agent")
    svc.create_agent(session, "no_versions")
    by_name = {a.name: (lv, lp) for a, lv, lp in svc.list_agents(session)}
    assert by_name == {"pub_agent": (1, 1), "draft_agent": (1, None), "no_versions": (None, None)}
    assert [a.name for a, *_ in svc.list_agents(session, AgentStatus.published)] == ["pub_agent"]


# ---------------------------------------------------------------- HTTP flow


def _new_version_body(summary: str = "Checks things") -> dict:
    return {
        "prompt_markdown": "# prompt\nline",
        "manifest": {"summary": summary, "tags": ["t"]},
        "bindings": [],
    }


def test_agent_http_lifecycle(client: TestClient) -> None:
    r = client.post("/api/v1/agents", json={"name": "http_agent", "description": "d"})
    assert r.status_code == 201
    aid = r.json()["id"]
    assert r.json()["latest_version"] is None and r.json()["domain"] == "toothbrush_cad"
    assert client.post("/api/v1/agents", json={"name": "http_agent"}).status_code == 409

    r = client.post(f"/api/v1/agents/{aid}/versions", json=_new_version_body())
    assert r.status_code == 201
    body = r.json()
    assert body["version"] == 1 and body["status"] == "draft" and body["has_embedding"] is True
    assert "manifest_embedding" not in body

    # publish without a test result -> 409 naming the missing result
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 409 and "no test result" in r.json()["detail"]

    r = client.post(
        f"/api/v1/agents/{aid}/versions/1/test-result", json={"passed": True, "notes": "all good"}
    )
    assert r.status_code == 200
    assert r.json()["test_result"]["passed"] is True and r.json()["test_result"]["recorded_at"]

    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "testing"})
    assert r.status_code == 200 and r.json()["status"] == "testing"
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 200 and r.json()["status"] == "published" and r.json()["published_at"]

    r = client.patch(f"/api/v1/agents/{aid}/versions/1", json={"manifest": {"summary": "new"}})
    assert r.status_code == 409 and "published" in r.json()["detail"]

    assert client.get(f"/api/v1/agents/{aid}").json()["latest_published_version"] == 1
    assert [a["name"] for a in client.get("/api/v1/agents", params={"status": "published"}).json()] == ["http_agent"]
    assert client.get("/api/v1/agents", params={"status": "draft"}).json() == []
    assert len(client.get(f"/api/v1/agents/{aid}/versions").json()) == 1
    assert client.get(f"/api/v1/agents/{aid}/versions/1").json()["status"] == "published"
    assert client.get(f"/api/v1/agents/{aid}/versions/7").status_code == 404
    assert client.post(f"/api/v1/agents/{aid}/versions/1/reembed").status_code == 200


def test_agent_http_validation(client: TestClient) -> None:
    aid = client.post("/api/v1/agents", json={"name": "v_agent"}).json()["id"]
    bad_manifest = {"prompt_markdown": "p", "manifest": {"summary": ""}}
    assert client.post(f"/api/v1/agents/{aid}/versions", json=bad_manifest).status_code == 422
    bad_binding = _new_version_body() | {"bindings": [{"kind": "agent", "name": "x", "version": 1}]}
    assert client.post(f"/api/v1/agents/{aid}/versions", json=bad_binding).status_code == 422
    bad_prov = _new_version_body() | {"provenance": {"nope": 1}}
    assert client.post(f"/api/v1/agents/{aid}/versions", json=bad_prov).status_code == 422
    client.post(f"/api/v1/agents/{aid}/versions", json=_new_version_body())
    assert client.patch(f"/api/v1/agents/{aid}/versions/1", json={}).status_code == 422
    assert client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "bogus"}).status_code == 422
    assert client.get("/api/v1/agents/00000000-0000-0000-0000-000000000000").status_code == 404


def test_agent_http_edit_and_binding_gate(client: TestClient) -> None:
    aid = client.post("/api/v1/agents", json={"name": "b_agent"}).json()["id"]
    body = _new_version_body() | {"bindings": [{"kind": "skill", "name": "later", "version": 1}]}
    client.post(f"/api/v1/agents/{aid}/versions", json=body)
    client.post(f"/api/v1/agents/{aid}/versions/1/test-result", json={"passed": True})
    client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "testing"})
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 409 and "skill 'later' v1" in r.json()["detail"]

    iid = client.post("/api/v1/registry/items", json={"kind": "skill", "name": "later"}).json()["id"]
    client.post(f"/api/v1/registry/items/{iid}/versions", json={"spec": {"instructions_md": "x"}})
    client.post(f"/api/v1/registry/items/{iid}/versions/1/publish")
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    assert r.status_code == 200


def test_a_transition_can_carry_a_reason_into_the_audit_trail(client: TestClient, session: Session) -> None:
    from app.audit import events as ev
    from app.services import audit_service

    aid = client.post("/api/v1/agents", json={"name": "reason_agent", "description": "d"}).json()["id"]
    client.post(f"/api/v1/agents/{aid}/versions", json=_new_version_body())
    client.post(f"/api/v1/agents/{aid}/versions/1/test-result", json={"passed": True, "notes": "ok"})
    client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "testing"})
    client.post(f"/api/v1/agents/{aid}/versions/1/transition", json={"to": "published"})
    r = client.post(f"/api/v1/agents/{aid}/versions/1/transition",
                    json={"to": "deprecated", "reason": "factory made a tool-bound agent; replaced"})  # fmt: skip
    assert r.status_code == 200 and r.json()["status"] == "deprecated"
    moves = [e for e in audit_service.list_events(session, event_type=ev.AGENT_VERSION_TRANSITION, limit=1000)
             if e.inputs["agent"] == "reason_agent"]  # fmt: skip
    assert moves[-1].inputs["reason"] == "factory made a tool-bound agent; replaced"
    assert "reason" not in moves[0].inputs  # optional: absent when not given
