"""The automatic build after an export: ordering, and that Neo4j trouble never touches ingest.

These need Postgres only (a stand-in replaces the graph build, or Neo4j is a driver that fails)."""
from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app import db
from app.services import graph_service
from tests.conftest import FakeStorage
from tests.graph_helpers import export_body, variant

REAL_BUILD = graph_service.build_in_background  # captured before the autouse fixture replaces it


@pytest.fixture(autouse=True)
def _clean(clean_designs: None, fake_storage: FakeStorage) -> None:
    pass


@pytest.fixture
def factory(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    f = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session_factory", lambda: f)
    monkeypatch.setattr(graph_service, "get_session_factory", lambda: f)
    return f


class DeadDriver:
    """Neo4j is down: every attempt to use it fails like an unreachable server does."""

    def __init__(self) -> None:
        self.attempts = 0

    def session(self, *a: Any, **kw: Any) -> Any:
        self.attempts += 1
        raise ServiceUnavailable("Couldn't connect to neo4j:7687 (resolved to ())")


def ingest(client: TestClient, fake: FakeStorage, **kw: Any) -> Any:
    body = export_body(fake, variant(), **kw)
    return client.post("/api/v1/designs/ingest", json=body, headers={"X-Actor": "cad-mcp", "X-Actor-Type": "system"})


def test_a_new_version_schedules_a_build_after_it_is_committed(
    committed_client: TestClient, fake_storage: FakeStorage, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def stand_in(design_id: uuid.UUID, version: int) -> None:
        # A different connection, like the real background task has: it sees the row only if the
        # ingest transaction has committed.
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT count(*) FROM design_versions WHERE design_id = :d AND version = :v"),
                {"d": design_id, "v": version},
            ).scalar()
            events = conn.execute(
                text("SELECT count(*) FROM audit_events WHERE event_type = 'design.version.created'")
            ).scalar()
        seen.append({"design_id": design_id, "version": version, "rows": rows, "events": events})

    monkeypatch.setattr(graph_service, "build_in_background", stand_in)
    r = ingest(committed_client, fake_storage)
    assert r.status_code == 201
    body = r.json()
    assert seen == [{"design_id": uuid.UUID(body["design_id"]), "version": 1, "rows": 1, "events": 1}]


def test_a_replay_does_not_schedule_a_build(
    committed_client: TestClient, fake_storage: FakeStorage, scheduled_builds: list[Any]
) -> None:
    body = export_body(fake_storage, variant())
    first = committed_client.post("/api/v1/designs/ingest", json=body)
    assert first.status_code == 201 and len(scheduled_builds) == 1
    again = committed_client.post("/api/v1/designs/ingest", json=body)
    assert again.status_code == 200 and again.json()["created"] is False
    assert len(scheduled_builds) == 1
    assert scheduled_builds[0] == (uuid.UUID(first.json()["design_id"]), 1)


def test_a_rejected_ingest_schedules_nothing(
    committed_client: TestClient, fake_storage: FakeStorage, scheduled_builds: list[Any]
) -> None:
    body = export_body(fake_storage, variant(), parent_version=5)  # parent that does not exist
    assert committed_client.post("/api/v1/designs/ingest", json=body).status_code in (404, 409, 422)
    assert scheduled_builds == []


def test_neo4j_outage_does_not_fail_ingest_and_is_audited(
    committed_client: TestClient,
    fake_storage: FakeStorage,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dead = DeadDriver()
    monkeypatch.setattr(graph_service, "build_in_background", REAL_BUILD)
    monkeypatch.setattr(graph_service, "get_driver", lambda: dead)

    r = ingest(committed_client, fake_storage)
    assert r.status_code == 201 and r.json()["created"] is True
    design_id = r.json()["design_id"]
    assert dead.attempts >= 1

    # the design really is stored ...
    assert committed_client.get(f"/api/v1/designs/{design_id}/versions/1").status_code == 200
    # ... and the failure is on the record
    events = committed_client.get("/api/v1/audit/events", params={"event_type": "graph.build.failed"}).json()
    assert len(events) == 1
    failed = events[0]
    assert failed["status"] == "error" and failed["actor_name"] == "graph-builder"
    assert failed["subject_type"] == "design_version" and "Neo4j is unreachable" in failed["output"]["error"]
    assert committed_client.get("/api/v1/audit/events", params={"event_type": "graph.design.built"}).json() == []
    assert committed_client.get("/api/v1/audit/verify").json()["ok"] is True

    # a second export while Neo4j is still down: also fine
    r2 = ingest(committed_client, fake_storage, design_id=uuid.UUID(design_id), parent_version=1)
    assert r2.status_code == 201 and r2.json()["version"] == 2


def test_background_build_never_raises(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_service, "get_driver", lambda: DeadDriver())
    REAL_BUILD(uuid.uuid4(), 1)  # unknown version, dead Neo4j: logged, not raised

    def boom() -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(graph_service, "get_session_factory", boom)
    REAL_BUILD(uuid.uuid4(), 1)


def test_graph_reads_say_503_when_neo4j_is_down(committed_client: TestClient) -> None:
    from app.api.deps import get_graph_driver
    from app.main import app

    app.dependency_overrides[get_graph_driver] = lambda: DeadDriver()
    d = uuid.uuid4()
    try:
        calls = [
            ("get", "/api/v1/graph/stats"),
            ("get", f"/api/v1/graph/designs/{d}/versions/1"),
            ("get", f"/api/v1/graph/designs/{d}/lineage"),
            ("get", f"/api/v1/graph/designs/{d}/versions/1/features"),
            ("get", f"/api/v1/graph/designs/{d}/diff?from=1&to=2"),
            ("get", f"/api/v1/graph/designs/{d}/versions/1/features/handle/provenance"),
            ("post", "/api/v1/graph/reconcile"),
        ]
        for method, url in calls:
            r = getattr(committed_client, method)(url)
            assert r.status_code == 503, (url, r.status_code, r.text)
            assert "Neo4j is unreachable" in r.json()["detail"] and "Traceback" not in r.text
    finally:
        app.dependency_overrides.pop(get_graph_driver, None)


def test_reconcile_with_neo4j_down_is_503_and_rebuild_audits_the_failure(
    committed_client: TestClient, fake_storage: FakeStorage, factory: sessionmaker[Session]
) -> None:
    from app.api.deps import get_graph_driver
    from app.main import app

    r = ingest(committed_client, fake_storage)
    d = r.json()["design_id"]
    app.dependency_overrides[get_graph_driver] = lambda: DeadDriver()
    try:
        resp = committed_client.post("/api/v1/graph/rebuild", params={"design_id": d, "version": 1})
    finally:
        app.dependency_overrides.pop(get_graph_driver, None)
    assert resp.status_code == 503 and "Neo4j is unreachable" in resp.json()["detail"]
    events = committed_client.get("/api/v1/audit/events", params={"event_type": "graph.build.failed"}).json()
    assert len(events) == 1


def test_an_unresolvable_neo4j_host_counts_as_unreachable(committed_client: TestClient) -> None:
    """With Neo4j's container stopped the driver raises a bare ValueError (DNS failure)."""
    from app.api.deps import get_graph_driver
    from app.main import app

    class NoSuchHost(DeadDriver):
        def session(self, *a: Any, **kw: Any) -> Any:
            raise ValueError("Cannot resolve address neo4j:7687")

    app.dependency_overrides[get_graph_driver] = lambda: NoSuchHost()
    try:
        r = committed_client.get("/api/v1/graph/stats")
    finally:
        app.dependency_overrides.pop(get_graph_driver, None)
    assert r.status_code == 503 and "Neo4j is unreachable" in r.json()["detail"]


def test_other_value_errors_are_not_mistaken_for_an_outage() -> None:
    with pytest.raises(ValueError, match="our own bug"):
        with graph_service.neo4j_errors():
            raise ValueError("our own bug")
