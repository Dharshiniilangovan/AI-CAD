from __future__ import annotations

import copy
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.actor import Actor
from app.config import get_settings
from app.models.audit import AuditEvent, Run
from app.models.design import Artifact, Design, DesignVersion
from app.schemas.designs import IngestIn
from app.services import audit_service, design_service
from tests.conftest import BACKEND_DIR, FakeStorage

API = "/api/v1"
SYSTEM_HEADERS = {"X-Actor": "cad-mcp", "X-Actor-Type": "system"}


def counts(session: Session) -> dict[str, int]:
    return {
        "designs": session.scalar(select(func.count()).select_from(Design)),
        "versions": session.scalar(select(func.count()).select_from(DesignVersion)),
        "artifacts": session.scalar(select(func.count()).select_from(Artifact)),
        "events": session.scalar(select(func.count()).select_from(AuditEvent)),
    }


def ingest(client: TestClient, body: dict[str, Any], **headers: str):
    return client.post(f"{API}/designs/ingest", json=body, headers=headers or SYSTEM_HEADERS)


def events(client: TestClient, **params: str) -> list[dict[str, Any]]:
    return client.get(f"{API}/audit/events", params=params).json()


# -------------------------------------------------------------------- ingest


def test_ingest_creates_design_version_one_artifacts_and_four_events(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    before = counts(session)
    body = fake_storage.make_export("demo1")
    r = ingest(client, body)
    assert r.status_code == 201
    out = r.json()
    assert out["version"] == 1 and out["created"] is True
    assert [a["kind"] for a in out["artifacts"]] == ["step", "iges"]
    assert {a["artifact_id"] for a in out["artifacts"]} == {a["artifact_id"] for a in body["artifacts"]}

    after = counts(session)
    assert after["designs"] - before["designs"] == 1
    assert after["versions"] - before["versions"] == 1
    assert after["artifacts"] - before["artifacts"] == 2
    assert after["events"] - before["events"] == 4

    design = session.get(Design, uuid.UUID(out["design_id"]))
    assert design is not None and design.name == "demo1" and design.created_by == "cad-mcp"

    design_events = [e for e in events(client) if e["subject_id"] and e["event_type"].startswith(("design.", "artifact."))]
    assert [e["event_type"] for e in design_events] == [
        "design.created",
        "design.version.created",
        "artifact.registered",
        "artifact.registered",
    ]
    version_event = design_events[1]
    assert version_event["subject_type"] == "design_version"
    assert version_event["inputs"] == {
        "design_id": out["design_id"],
        "version": 1,
        "parent_version": None,
        "spec_sha256": body["spec_sha256"],
    }
    assert version_event["output"] == {
        "total_volume_mm3": 49912.6,
        "min_wall_thickness_mm": 1.6,
        "margin_percent": 16.65,
        "head_angle_deg": 10.0,
        "parts_valid": True,
    }
    for e, a in zip(design_events[2:], out["artifacts"]):
        assert e["subject_type"] == "artifact" and e["subject_id"] == a["artifact_id"]
        assert e["parent_event_id"] == version_event["id"]
        assert e["output"] == {
            "kind": a["kind"],
            "filename": a["filename"],
            "sha256": a["sha256"],
            "size_bytes": a["size_bytes"],
        }


def test_second_ingest_with_design_id_is_version_two_with_parent(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    first = ingest(client, fake_storage.make_export("d")).json()
    r = ingest(
        client,
        fake_storage.make_export("d", design_id=first["design_id"], parent_version=1, head_angle=14),
    )
    assert r.status_code == 201
    assert r.json()["version"] == 2 and r.json()["design_id"] == first["design_id"]
    v2 = client.get(f"{API}/designs/{first['design_id']}/versions/2").json()
    assert v2["parent_version"] == 1
    assert v2["spec"]["neck"]["head_angle_deg"] == 14
    # No second design.created event for an existing design.
    assert len(events(client, event_type="design.created")) == 1
    assert len(events(client, event_type="design.version.created")) == 2


def test_run_id_is_stored_and_put_on_the_events(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    run = client.post(f"{API}/runs", json={"request_text": "design it"}).json()
    r = ingest(client, fake_storage.make_export(run_id=run["id"]))
    assert r.status_code == 201
    version = client.get(f"{API}/designs/{r.json()['design_id']}/versions/1").json()
    assert version["run_id"] == run["id"]
    trace_types = [e["event_type"] for e in client.get(f"{API}/runs/{run['id']}/events").json()]
    assert trace_types == [
        "run.created",
        "design.created",
        "design.version.created",
        "artifact.registered",
        "artifact.registered",
    ]


def test_unknown_run_is_404(client: TestClient, session: Session, fake_storage: FakeStorage) -> None:
    before = counts(session)
    r = ingest(client, fake_storage.make_export(run_id=uuid.uuid4()))
    assert r.status_code == 404 and "Run" in r.json()["detail"]
    assert counts(session) == before


def test_unknown_design_is_404(client: TestClient, session: Session, fake_storage: FakeStorage) -> None:
    before = counts(session)
    r = ingest(client, fake_storage.make_export(design_id=uuid.uuid4()))
    assert r.status_code == 404 and "Design" in r.json()["detail"]
    assert counts(session) == before


def test_unknown_parent_version_is_422_and_persists_nothing(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    design_id = ingest(client, fake_storage.make_export()).json()["design_id"]
    before = counts(session)
    r = ingest(client, fake_storage.make_export(design_id=design_id, parent_version=5))
    assert r.status_code == 422
    assert "parent_version=5 does not exist" in r.json()["detail"]
    assert "latest version is 1" in r.json()["detail"]
    assert counts(session) == before


def test_parent_version_on_a_new_design_is_422(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    before = counts(session)
    r = ingest(client, fake_storage.make_export(parent_version=1))
    assert r.status_code == 422 and "no versions yet" in r.json()["detail"]
    assert counts(session) == before  # the design created for it was rolled back too


@pytest.mark.parametrize("problem", ["missing_object", "missing_meta", "size", "sha"])
def test_object_problems_are_422_naming_the_artifact_and_persist_nothing(
    client: TestClient, session: Session, fake_storage: FakeStorage, problem: str
) -> None:
    body = fake_storage.make_export()
    bad = body["artifacts"][1]
    if problem == "missing_object":
        del fake_storage.objects[bad["object_key"]]
        expect = "does not exist in storage"
    elif problem == "missing_meta":
        del fake_storage.objects[f"artifacts/{bad['artifact_id']}/meta.json"]
        expect = "meta.json does not exist"
    elif problem == "size":
        bad["size_bytes"] += 1
        expect = "does not match the stored object"
    else:
        bad["sha256"] = "0" * 64
        expect = "does not match the sha256 in"
    before = counts(session)
    r = ingest(client, body)
    assert r.status_code == 422
    assert bad["artifact_id"] in r.json()["detail"] and expect in r.json()["detail"]
    assert body["artifacts"][0]["artifact_id"] not in r.json()["detail"]
    assert counts(session) == before


def test_all_object_problems_are_reported_together(
    client: TestClient, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export()
    for a in body["artifacts"]:
        a["size_bytes"] += 1
    detail = ingest(client, body).json()["detail"]
    assert all(a["artifact_id"] in detail for a in body["artifacts"])


def test_storage_outage_is_503_and_persists_nothing(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export()
    fake_storage.unavailable = True
    before = counts(session)
    r = ingest(client, body)
    assert r.status_code == 503 and "unavailable" in r.json()["detail"]
    assert counts(session) == before


def test_replay_returns_the_existing_version_and_writes_nothing(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export()
    first = ingest(client, body)
    assert first.status_code == 201
    before = counts(session)

    again = ingest(client, body)
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["version"] == 1
    assert again.json()["design_id"] == first.json()["design_id"]
    assert again.json()["artifacts"] == first.json()["artifacts"]
    assert counts(session) == before

    # Replaying with the design id (or even after the objects vanished) is still a replay.
    body["design_id"] = first.json()["design_id"]
    fake_storage.objects.clear()
    assert ingest(client, body).status_code == 200
    assert counts(session) == before


def test_replay_under_a_different_design_is_409(
    client: TestClient, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export()
    ingest(client, body)
    other = ingest(client, fake_storage.make_export("other")).json()["design_id"]
    body["design_id"] = other
    r = ingest(client, body)
    assert r.status_code == 409 and "already registered under design" in r.json()["detail"]


def test_replay_with_different_content_is_409(client: TestClient, fake_storage: FakeStorage) -> None:
    body = fake_storage.make_export()
    ingest(client, body)
    body["artifacts"][0]["sha256"] = "f" * 64
    r = ingest(client, body)
    assert r.status_code == 409 and body["artifacts"][0]["artifact_id"] in r.json()["detail"]


def test_clashing_artifact_id_with_a_different_set_is_409(
    client: TestClient, session: Session, fake_storage: FakeStorage
) -> None:
    first = fake_storage.make_export()
    ingest(client, first)
    before = counts(session)

    # One known artifact plus a new one.
    mixed = fake_storage.make_export()
    mixed["artifacts"][0] = copy.deepcopy(first["artifacts"][0])
    r = ingest(client, mixed)
    assert r.status_code == 409
    assert first["artifacts"][0]["artifact_id"] in r.json()["detail"]
    assert mixed["artifacts"][1]["artifact_id"] not in r.json()["detail"]

    # A strict subset of an existing version is not a replay either.
    subset = copy.deepcopy(first)
    subset["artifacts"] = subset["artifacts"][:1]
    r = ingest(client, subset)
    assert r.status_code == 409 and first["artifacts"][0]["artifact_id"] in r.json()["detail"]
    assert counts(session) == before


@pytest.mark.parametrize(
    "mutate, fragment",
    [
        (lambda b: b["artifacts"][0].update(object_key="artifacts/other/x.step"), "object_key must be"),
        (lambda b: b["artifacts"][0].update(filename="../x.step"), "filename"),
        (lambda b: b["artifacts"][0].update(sha256="abc"), "sha256"),
        (lambda b: b["artifacts"][0].update(kind="stl"), "kind"),
        (lambda b: b["artifacts"].append(copy.deepcopy(b["artifacts"][0])), "repeat an artifact_id"),
        (lambda b: b.update(artifacts=[]), "artifacts"),
        (lambda b: b.update(design_name=" "), "design_name"),
        (lambda b: b.update(parent_version=0), "parent_version"),
        (lambda b: b.update(design_id="nope"), "design_id"),
        (lambda b: b.pop("spec"), "spec"),
    ],
)
def test_invalid_bodies_are_422(
    client: TestClient, session: Session, fake_storage: FakeStorage, mutate: Any, fragment: str
) -> None:
    body = fake_storage.make_export()
    mutate(body)
    before = counts(session)
    r = ingest(client, body)
    assert r.status_code == 422 and fragment in r.text
    assert counts(session) == before


def test_actor_headers_end_up_on_the_events(
    client: TestClient, fake_storage: FakeStorage
) -> None:
    ingest(client, fake_storage.make_export(), **{"X-Actor": "cad-mcp", "X-Actor-Type": "system"})
    ingest(client, fake_storage.make_export(), **{"X-Actor": "alice"})
    ingest(client, fake_storage.make_export(), **{"X-Actor-Type": "agent"})
    got = [
        (e["actor_name"], e["actor_type"])
        for e in events(client, event_type="design.version.created")
    ]
    assert got == [("cad-mcp", "system"), ("alice", "user"), ("agent", "agent")]


@pytest.mark.parametrize("value", ["robot", "SYSTEM", "admin"])
def test_invalid_actor_type_is_422(
    client: TestClient, session: Session, fake_storage: FakeStorage, value: str
) -> None:
    before = counts(session)
    r = ingest(client, fake_storage.make_export(), **{"X-Actor": "x", "X-Actor-Type": value})
    assert r.status_code == 422 and "X-Actor-Type must be one of" in r.json()["detail"]
    assert counts(session) == before
    # The header applies to every endpoint that records events.
    assert (
        client.post(
            f"{API}/runs", json={"request_text": "x"}, headers={"X-Actor-Type": value}
        ).status_code
        == 422
    )


def test_audit_chain_still_verifies(client: TestClient, fake_storage: FakeStorage) -> None:
    ingest(client, fake_storage.make_export())
    ingest(client, fake_storage.make_export())
    verify = client.get(f"{API}/audit/verify").json()
    assert verify["ok"] is True and verify["checked"] >= 8


# --------------------------------------------------------------------- reads


def test_list_and_detail_endpoints(client: TestClient, fake_storage: FakeStorage) -> None:
    d1 = ingest(client, fake_storage.make_export("first")).json()["design_id"]
    ingest(client, fake_storage.make_export("first", design_id=d1, parent_version=1, head_angle=14))
    d2 = ingest(client, fake_storage.make_export("second")).json()["design_id"]

    listing = client.get(f"{API}/designs").json()
    assert [d["id"] for d in listing] == [d2, d1]  # newest first
    by_id = {d["id"]: d for d in listing}
    assert by_id[d1]["latest_version"] == 2 and by_id[d1]["version_count"] == 2
    assert by_id[d2]["latest_version"] == 1 and by_id[d2]["name"] == "second"
    assert [d["id"] for d in client.get(f"{API}/designs", params={"limit": 1}).json()] == [d2]
    assert [d["id"] for d in client.get(f"{API}/designs", params={"limit": 1, "offset": 1}).json()] == [d1]
    assert client.get(f"{API}/designs", params={"limit": 0}).status_code == 422

    detail = client.get(f"{API}/designs/{d1}").json()
    assert detail["name"] == "first" and detail["latest_version"] == 2

    versions = client.get(f"{API}/designs/{d1}/versions").json()
    assert [(v["version"], v["parent_version"]) for v in versions] == [(1, None), (2, 1)]
    assert versions[1]["spec"]["neck"]["head_angle_deg"] == 14
    assert versions[1]["metrics"]["head"]["head_angle_deg"] == 14
    assert [len(v["artifacts"]) for v in versions] == [2, 2]
    assert len(client.get(f"{API}/designs/{d1}/versions", params={"limit": 1}).json()) == 1

    full = client.get(f"{API}/designs/{d1}/versions/1").json()
    assert set(full) >= {"spec", "metrics", "features", "mates", "roundtrip", "artifacts"}
    assert [a["kind"] for a in full["artifacts"]] == ["step", "iges"]
    assert full["artifacts"][0]["design_id"] == d1 and full["artifacts"][0]["version"] == 1

    assert client.get(f"{API}/designs/{uuid.uuid4()}").status_code == 404
    assert client.get(f"{API}/designs/{uuid.uuid4()}/versions").status_code == 404
    assert client.get(f"{API}/designs/{d1}/versions/9").status_code == 404
    assert client.get(f"{API}/designs/{d1}/versions/x").status_code == 422
    assert client.get(f"{API}/designs/not-a-uuid").status_code == 422


def test_artifact_metadata(client: TestClient, fake_storage: FakeStorage) -> None:
    body = fake_storage.make_export()
    out = ingest(client, body).json()
    step = body["artifacts"][0]
    got = client.get(f"{API}/artifacts/{step['artifact_id']}").json()
    assert got["artifact_id"] == step["artifact_id"]
    assert got["design_id"] == out["design_id"] and got["version"] == 1
    assert (got["sha256"], got["size_bytes"], got["object_key"]) == (
        step["sha256"],
        step["size_bytes"],
        step["object_key"],
    )
    assert client.get(f"{API}/artifacts/{uuid.uuid4()}").status_code == 404


def test_download_streams_the_exact_bytes_with_headers(
    client: TestClient, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export("brush")
    ingest(client, body)
    for a in body["artifacts"]:
        r = client.get(f"{API}/artifacts/{a['artifact_id']}/download")
        assert r.status_code == 200
        assert r.content == fake_storage.objects[a["object_key"]]
        assert r.headers["content-length"] == str(a["size_bytes"])
        assert r.headers["content-type"] == a["content_type"]
        assert r.headers["content-disposition"] == f'attachment; filename="{a["filename"]}"'


def test_download_errors(client: TestClient, fake_storage: FakeStorage) -> None:
    assert client.get(f"{API}/artifacts/{uuid.uuid4()}/download").status_code == 404
    body = fake_storage.make_export()
    ingest(client, body)
    key = body["artifacts"][0]["object_key"]
    del fake_storage.objects[key]
    r = client.get(f"{API}/artifacts/{body['artifacts'][0]['artifact_id']}/download")
    assert r.status_code == 404 and "missing from storage" in r.json()["detail"]
    fake_storage.unavailable = True
    r = client.get(f"{API}/artifacts/{body['artifacts'][1]['artifact_id']}/download")
    assert r.status_code == 503


# ----------------------------------------------------------- constraints / DDL


def test_database_constraints(session: Session) -> None:
    design = Design(name="x")
    session.add(design)
    session.flush()

    def version(number: int, parent: int | None) -> DesignVersion:
        return DesignVersion(
            design_id=design.id, version=number, parent_version=parent, spec={}, spec_sha256="s",
            metrics={}, features=[], mates=[], roundtrip={},
        )

    session.add(version(1, None))
    session.flush()
    for bad in (version(1, None), version(2, 2), version(2, 3), version(0, None)):
        with pytest.raises(IntegrityError):
            with session.begin_nested():
                session.add(bad)
                session.flush()
    with pytest.raises(IntegrityError):  # no cascade: a design with versions cannot be deleted
        with session.begin_nested():
            session.execute(text("DELETE FROM designs WHERE id = :i"), {"i": design.id})


def test_migration_0004_upgrade_and_downgrade() -> None:
    name = "aicad_migration_test"
    base = make_url(get_settings().database_url)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    engine = create_engine(url)
    tables = {"designs", "design_versions", "artifacts"}

    def enum_exists() -> bool:
        with engine.connect() as conn:
            return bool(conn.execute(text("SELECT 1 FROM pg_type WHERE typname = 'artifact_kind'")).scalar())

    try:
        command.upgrade(cfg, "0003")
        assert not tables & set(inspect(engine).get_table_names()) and not enum_exists()
        command.upgrade(cfg, "head")
        insp = inspect(engine)
        assert tables <= set(insp.get_table_names()) and enum_exists()
        for table in ("design_versions", "artifacts"):
            for fk in insp.get_foreign_keys(table):
                assert not fk["options"].get("ondelete"), fk
        assert {i["name"] for i in insp.get_indexes("artifacts")} >= {"ix_artifacts_design_version_id"}
        assert {u["name"] for u in insp.get_unique_constraints("artifacts")} == {"uq_artifacts_object_key"}
        with engine.connect() as conn:
            labels = conn.execute(text("SELECT unnest(enum_range(NULL::artifact_kind))::text")).scalars().all()
        assert labels == ["step", "iges"]

        command.downgrade(cfg, "0003")
        assert not tables & set(inspect(engine).get_table_names()) and not enum_exists()
        assert "audit_events" in inspect(engine).get_table_names()
        command.upgrade(cfg, "head")
        assert tables <= set(inspect(engine).get_table_names()) and enum_exists()
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


# ---------------------------------------------------------------- concurrency


def _ingest_in_own_transaction(engine: Engine, body: dict[str, Any], barrier: Barrier) -> tuple[int, bool]:
    payload = IngestIn.model_validate(body)
    with Session(engine) as s:
        barrier.wait(timeout=10)
        try:
            result = design_service.ingest_export(s, payload, Actor.system("cad-mcp"))
            s.commit()
        except Exception:
            s.rollback()
            raise
        return result.version.version, result.created


def test_concurrent_ingests_get_distinct_consecutive_versions(
    engine: Engine, clean_designs: None, fake_storage: FakeStorage
) -> None:
    with Session(engine) as s:
        design = Design(name="race")
        s.add(design)
        s.commit()
        design_id = design.id
    bodies = [fake_storage.make_export("race", design_id=design_id) for _ in range(2)]
    barrier = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda b: _ingest_in_own_transaction(engine, b, barrier), bodies))

    assert sorted(v for v, _ in results) == [1, 2] and all(created for _, created in results)
    with Session(engine) as s:
        rows = s.execute(
            select(DesignVersion.version, func.count(Artifact.id))
            .join(Artifact, Artifact.design_version_id == DesignVersion.id)
            .where(DesignVersion.design_id == design_id)
            .group_by(DesignVersion.version)
            .order_by(DesignVersion.version)
        ).all()
        assert rows == [(1, 2), (2, 2)]
        types = s.scalars(select(AuditEvent.event_type).order_by(AuditEvent.seq)).all()
        assert sorted(types) == ["artifact.registered"] * 4 + ["design.version.created"] * 2
        assert audit_service.verify_chain(s)["ok"] is True


def test_concurrent_identical_replays_register_one_version(
    engine: Engine, clean_designs: None, fake_storage: FakeStorage
) -> None:
    body = fake_storage.make_export("same")
    barrier = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda b: _ingest_in_own_transaction(engine, b, barrier), [body, body]))

    assert sorted(results) == [(1, False), (1, True)]
    with Session(engine) as s:
        assert s.scalar(select(func.count()).select_from(Design)) == 1
        assert s.scalar(select(func.count()).select_from(DesignVersion)) == 1
        assert s.scalar(select(func.count()).select_from(Artifact)) == 2
        types = s.scalars(select(AuditEvent.event_type).order_by(AuditEvent.seq)).all()
        assert types == ["design.created", "design.version.created", "artifact.registered", "artifact.registered"]
        assert audit_service.verify_chain(s)["ok"] is True


def test_concurrent_runs_in_a_run_keep_the_run_link(
    engine: Engine, clean_designs: None, fake_storage: FakeStorage
) -> None:
    with Session(engine) as s:
        run = Run(request_text="r")
        s.add(run)
        s.commit()
        run_id = run.id
    body = fake_storage.make_export(run_id=run_id)
    assert _ingest_in_own_transaction(engine, body, Barrier(1)) == (1, True)
    with Session(engine) as s:
        assert s.scalar(select(DesignVersion.run_id)) == run_id
