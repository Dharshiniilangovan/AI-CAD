from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.audit.actor import SYSTEM, Actor
from app.llm import client as llm_client
from app.models.enums import RunStatus
from app.services import audit_service, run_service
from app.services.errors import Conflict, Invalid, NotFound
from tests.conftest import make_llm, ollama_reply

API = "/api/v1"


def _new_run(client: TestClient, text_: str = "design a handle") -> dict:
    r = client.post(f"{API}/runs", json={"request_text": text_})
    assert r.status_code == 201
    return r.json()


# --------------------------------------------------------------------- runs


def test_create_and_get_run(client: TestClient) -> None:
    run = _new_run(client)
    assert run["status"] == "pending" and run["finished_at"] is None and run["summary"] is None
    assert client.get(f"{API}/runs/{run['id']}").json()["request_text"] == "design a handle"
    assert client.post(f"{API}/runs", json={"request_text": ""}).status_code == 422
    assert client.post(f"{API}/runs", json={}).status_code == 422
    assert client.get(f"{API}/runs/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get(f"{API}/runs/not-a-uuid").status_code == 422


def test_create_run_records_run_created_event(client: TestClient) -> None:
    run = _new_run(client)
    (e,) = client.get(f"{API}/runs/{run['id']}/events").json()
    assert e["event_type"] == "run.created" and e["run_id"] == run["id"]
    assert e["inputs"] == {"request_text": "design a handle"}
    assert e["subject_type"] == "run" and e["subject_id"] == run["id"]
    assert e["actor_name"] == "user"


def test_list_runs_filters_and_paging(client: TestClient, session: Session) -> None:
    a, b, c = (_new_run(client, f"r{i}") for i in range(3))
    run_service.set_status(session, uuid.UUID(b["id"]), RunStatus.running)
    run_service.finish_run(session, uuid.UUID(c["id"]), RunStatus.failed, {"why": "x"})

    def ids(**params):
        return [r["id"] for r in client.get(f"{API}/runs", params=params).json()]

    assert set(ids()) == {a["id"], b["id"], c["id"]}
    assert ids(status="pending") == [a["id"]]
    assert ids(status="running") == [b["id"]]
    assert ids(status="failed") == [c["id"]]
    assert len(ids(limit=2)) == 2 and len(ids(limit=2, offset=2)) == 1
    assert client.get(f"{API}/runs", params={"status": "bogus"}).status_code == 422
    assert client.get(f"{API}/runs", params={"limit": 0}).status_code == 422
    assert client.get(f"{API}/runs", params={"limit": 201}).status_code == 422
    assert client.get(f"{API}/runs", params={"offset": -1}).status_code == 422


def test_run_lifecycle_rules(session: Session) -> None:
    run = run_service.create_run(session, "x")
    with pytest.raises(Invalid):
        run_service.set_status(session, run.id, RunStatus.succeeded)
    run_service.set_status(session, run.id, RunStatus.running)
    with pytest.raises(Conflict, match="only pending"):
        run_service.set_status(session, run.id, RunStatus.running)
    with pytest.raises(Invalid):
        run_service.finish_run(session, run.id, RunStatus.running)
    done = run_service.finish_run(session, run.id, RunStatus.blocked, {"gate": "dfm"}, actor=Actor.agent("v", 1))
    assert done.status == RunStatus.blocked and done.finished_at is not None
    with pytest.raises(Conflict, match="already blocked"):
        run_service.finish_run(session, run.id, RunStatus.succeeded)
    with pytest.raises(NotFound):
        run_service.get_run(session, uuid.uuid4())
    fin = audit_service.list_events(session, run_id=run.id, event_type="run.finished")[0]
    assert fin.inputs == {"from_status": "running", "to_status": "blocked"}
    assert fin.output == {"status": "blocked", "summary": {"gate": "dfm"}} and fin.actor_name == "v@v1"
    assert fin.status.value == "blocked"


def test_run_events_ordered_by_seq_and_trace_tree(client: TestClient, session: Session) -> None:
    run = _new_run(client)
    rid = uuid.UUID(run["id"])
    root = audit_service.list_events(session, run_id=rid)[0]
    a = audit_service.record(session, "step.a", SYSTEM, run_id=rid, parent_event_id=root.id, inputs={"k": 1})
    audit_service.record(session, "step.a.1", SYSTEM, run_id=rid, parent_event_id=a.id, reasoning="why")
    audit_service.record(session, "step.b", SYSTEM, run_id=rid, parent_event_id=root.id)

    events = client.get(f"{API}/runs/{run['id']}/events").json()
    assert [e["event_type"] for e in events] == ["run.created", "step.a", "step.a.1", "step.b"]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)

    tree = client.get(f"{API}/runs/{run['id']}/trace").json()
    assert tree["run_id"] == run["id"] and tree["event_count"] == 4
    (root_node,) = tree["roots"]
    assert root_node["event_type"] == "run.created"
    assert set(root_node) == {"id", "seq", "ts", "actor", "event_type", "status", "inputs",
                              "reasoning", "output", "metadata", "children"}
    kids = root_node["children"]
    assert [k["event_type"] for k in kids] == ["step.a", "step.b"]
    assert kids[0]["inputs"] == {"k": 1}
    assert kids[0]["children"][0]["event_type"] == "step.a.1" and kids[0]["children"][0]["reasoning"] == "why"
    assert kids[0]["actor"] == {"type": "system", "name": "system"}

    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"{API}/runs/{missing}/events").status_code == 404
    assert client.get(f"{API}/runs/{missing}/trace").status_code == 404


# -------------------------------------------------------------------- audit


def test_audit_event_endpoints(client: TestClient, session: Session) -> None:
    run = _new_run(client)
    r = client.post(f"{API}/agents", json={"name": "aud"}, headers={"X-Actor": "ann"})
    assert r.status_code == 201

    allev = client.get(f"{API}/audit/events").json()
    assert [e["event_type"] for e in allev] == ["run.created", "agent.created"]
    first = allev[0]
    assert set(first) == {"id", "seq", "ts", "run_id", "parent_event_id", "actor_type", "actor_name",
                          "event_type", "subject_type", "subject_id", "status", "inputs", "reasoning",
                          "output", "metadata", "prev_hash", "hash"}
    assert first["prev_hash"] == "0" * 64 and allev[1]["prev_hash"] == first["hash"]

    assert [e["event_type"] for e in client.get(f"{API}/audit/events", params={"run_id": run["id"]}).json()] == ["run.created"]
    assert [e["actor_name"] for e in client.get(f"{API}/audit/events", params={"actor_name": "ann"}).json()] == ["ann"]
    assert len(client.get(f"{API}/audit/events", params={"subject_type": "agent"}).json()) == 1
    assert len(client.get(f"{API}/audit/events", params={"status": "ok"}).json()) == 2
    assert client.get(f"{API}/audit/events", params={"status": "error"}).json() == []
    assert len(client.get(f"{API}/audit/events", params={"limit": 1}).json()) == 1
    assert client.get(f"{API}/audit/events", params={"limit": 1, "offset": 1}).json()[0]["event_type"] == "agent.created"

    one = client.get(f"{API}/audit/events/{first['id']}")
    assert one.status_code == 200 and one.json()["hash"] == first["hash"]
    assert client.get(f"{API}/audit/events/00000000-0000-0000-0000-000000000000").status_code == 404


@pytest.mark.parametrize(
    "params",
    [{"status": "bogus"}, {"limit": 0}, {"limit": 501}, {"offset": -1}, {"run_id": "nope"}],
)
def test_audit_event_filter_validation(client: TestClient, params: dict) -> None:
    assert client.get(f"{API}/audit/events", params=params).status_code == 422


def test_audit_verify_endpoint(client: TestClient, session: Session) -> None:
    for i in range(3):
        client.post(f"{API}/agents", json={"name": f"v{i}"})
    n = session.scalar(text("SELECT count(*) FROM audit_events"))
    assert client.get(f"{API}/audit/verify").json() == {
        "ok": True, "checked": n, "first_bad_seq": None, "reason": None,
    }
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    session.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
    seq = session.scalar(text("SELECT seq FROM audit_events ORDER BY seq OFFSET 1 LIMIT 1"))
    session.execute(text("UPDATE audit_events SET actor_name = 'mallory' WHERE seq = :s"), {"s": seq})
    body = client.get(f"{API}/audit/verify").json()
    assert body["ok"] is False and body["first_bad_seq"] == seq and body["checked"] == 1


# --------------------------------------------------------------- /llm/test


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch):
    def install(*replies, **settings):
        client, fake = make_llm(*replies, **settings)
        monkeypatch.setattr(llm_client, "get_llm_client", lambda: client)
        return fake

    return install


def test_llm_test_endpoint_without_run(client: TestClient, fake_llm) -> None:
    fake = fake_llm(ollama_reply("pong", thinking="hmm", prompt_eval_count=12, eval_count=4))
    r = client.post(f"{API}/llm/test", json={"tier": "worker", "prompt": "Reply with the single word: pong"})
    assert r.status_code == 200
    assert r.json() == {
        "content": "pong", "thinking": "hmm", "model": "qwen3:4b",
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "duration_ms": 2000.0},
    }
    assert fake.requests[0]["messages"] == [{"role": "user", "content": "Reply with the single word: pong"}]
    assert client.get(f"{API}/audit/events", params={"event_type": "llm.call"}).json() == []


def test_llm_test_endpoint_audits_when_run_given(client: TestClient, fake_llm) -> None:
    fake = fake_llm(ollama_reply("pong", thinking="plan", prompt_eval_count=9, eval_count=3))
    run = _new_run(client)
    r = client.post(
        f"{API}/llm/test",
        json={"tier": "planner", "prompt": "ping", "run_id": run["id"], "think": False},
        headers={"X-Actor": "operator"},
    )
    assert r.status_code == 200 and r.json()["model"] == "qwen3:8b"
    assert fake.requests[0]["think"] is False
    events = client.get(f"{API}/runs/{run['id']}/events").json()
    llm = [e for e in events if e["event_type"] == "llm.call"]
    assert len(llm) == 1
    e = llm[0]
    assert e["reasoning"] == "plan" and e["output"] == {"content": "pong"}
    assert e["inputs"]["messages"] == [{"role": "user", "content": "ping"}] and e["inputs"]["tier"] == "planner"
    assert e["actor_name"] == "operator" and e["status"] == "ok"
    root = next(x for x in events if x["event_type"] == "run.created")
    assert e["parent_event_id"] == root["id"]
    tree = client.get(f"{API}/runs/{run['id']}/trace").json()
    assert [r["event_type"] for r in tree["roots"]] == ["run.created"]
    assert [c["event_type"] for c in tree["roots"][0]["children"]] == ["llm.call"]
    assert e["metadata"]["prompt_tokens"] == 9 and e["metadata"]["completion_tokens"] == 3


def test_llm_test_endpoint_errors(client: TestClient, fake_llm) -> None:
    fake_llm(httpx.ConnectError("down"))
    run = _new_run(client)
    r = client.post(f"{API}/llm/test", json={"tier": "worker", "prompt": "x", "run_id": run["id"]})
    assert r.status_code == 503 and "Could not reach Ollama" in r.json()["detail"]
    # the error event is kept even though the request failed
    llm = [e for e in client.get(f"{API}/runs/{run['id']}/events").json() if e["event_type"] == "llm.call"]
    assert len(llm) == 1 and llm[0]["status"] == "error"

    assert client.post(f"{API}/llm/test", json={"tier": "worker", "prompt": "x",
                                                  "run_id": "00000000-0000-0000-0000-000000000000"}).status_code == 404
    assert client.post(f"{API}/llm/test", json={"tier": "nope", "prompt": "x"}).status_code == 422
    assert client.post(f"{API}/llm/test", json={"tier": "worker", "prompt": ""}).status_code == 422
