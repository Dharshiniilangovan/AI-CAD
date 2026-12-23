from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.enums import AgentStatus
from app.services import agent_service as svc
from app.services import embedding_service
from app.services.errors import Unavailable
from tests.conftest import make_agent_version, publish_agent_version


def _agent(session: Session, name: str, summary: str, publish: bool = True):
    agent, ver = make_agent_version(session, name, summary)
    if publish:
        publish_agent_version(session, agent, ver)
    return agent, ver


def test_search_orders_by_score_and_scores_are_1_minus_distance(session: Session) -> None:
    from tests.conftest import fake_embed

    summaries = {
        "wall_agent": "check wall thickness and draft angles for moulding",
        "seal_agent": "gasket groove for waterproofing seals",
        "grip_agent": "handle grip diameter ergonomics",
    }
    for name, summary in summaries.items():
        _agent(session, name, summary)

    query = "check wall thickness and draft angles"
    hits = svc.search(session, query, k=3)
    assert hits[0][1].name == "wall_agent"
    scores = [s for *_, s in hits]
    assert scores == sorted(scores, reverse=True) and scores[0] > scores[1]

    # score == 1 - cosine distance == cosine similarity (vectors are unit length)
    q = fake_embed(query)
    for ver, agent, score in hits:
        text = embedding_service.manifest_to_text(ver.manifest)
        expected = sum(x * y for x, y in zip(q, fake_embed(text)))
        assert score == pytest.approx(expected, abs=1e-6), agent.name

    hits = svc.search(session, "gasket groove waterproofing", k=1)
    assert [a.name for _, a, _ in hits] == ["seal_agent"]


def test_search_only_published_non_deprecated(session: Session) -> None:
    pub, pv = _agent(session, "pub", "wall thickness checker")
    _agent(session, "draft_only", "wall thickness checker draft", publish=False)
    dep, dv = _agent(session, "dep", "wall thickness checker deprecated")
    svc.transition(session, dep, dv.version, AgentStatus.deprecated)
    testing, tv = make_agent_version(session, "testing_one", "wall thickness checker testing")
    svc.transition(session, testing, tv.version, AgentStatus.testing)

    names = [a.name for _, a, _ in svc.search(session, "wall thickness checker", k=10)]
    assert names == ["pub"]


def test_search_skips_versions_without_embedding(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import fake_embed

    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    _agent(session, "no_emb", "wall thickness")
    monkeypatch.setattr(embedding_service, "embed_text", fake_embed)
    _agent(session, "with_emb", "wall thickness")
    assert [a.name for _, a, _ in svc.search(session, "wall thickness")] == ["with_emb"]


def test_search_respects_k(session: Session) -> None:
    for i in range(4):
        _agent(session, f"a{i}", f"wall thickness variant {i}")
    assert len(svc.search(session, "wall thickness", k=2)) == 2


def test_search_unavailable_when_query_cannot_be_embedded(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    with pytest.raises(Unavailable):
        svc.search(session, "anything")


def test_search_http(client: TestClient, session: Session) -> None:
    _agent(session, "wall_agent", "check wall thickness and draft angles")
    _agent(session, "seal_agent", "gasket groove for waterproofing")
    r = client.get("/api/v1/agents/search", params={"q": "gasket groove waterproofing", "k": 2})
    assert r.status_code == 200
    body = r.json()
    assert body[0]["agent_name"] == "seal_agent" and body[0]["version"] == 1
    assert set(body[0]) == {"agent_id", "agent_name", "version", "score", "summary", "tags"}
    assert body[0]["score"] > body[1]["score"]
    assert client.get("/api/v1/agents/search", params={"q": "x", "k": 0}).status_code == 422
    assert client.get("/api/v1/agents/search").status_code == 422


def test_search_http_503_when_ollama_down(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    r = client.get("/api/v1/agents/search", params={"q": "x"})
    assert r.status_code == 503 and "Ollama" in r.json()["detail"]
