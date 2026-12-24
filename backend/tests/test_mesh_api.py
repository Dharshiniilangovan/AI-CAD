"""GET /api/v1/designs/{id}/versions/{v}/mesh: lazy generation through cad-mcp, MinIO cache, errors."""
from __future__ import annotations

import struct
import uuid
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.audit import AuditEvent
from app.models.design import Artifact
from app.models.enums import ItemKind
from app.services import mesh_service
from tests.conftest import FakeStorage, make_published_item

CAD_URL = "http://cad.test:8001/mcp"


def stl(triangles: int = 2) -> bytes:
    body = b"".join(struct.pack("<12fH", *([0.0] * 3), 0, 0, 0, 1, 0, 0, 0, 1, 0, 0) for _ in range(triangles))
    return b"\0" * 80 + struct.pack("<I", triangles) + body


class FakeCad:
    """Stands in for request_mesh; records calls and checks no transaction is open."""

    def __init__(self, session: Session, result: mesh_service.GeneratedMesh | Exception | None = None) -> None:
        self.session = session
        self.calls: list[tuple[str, bytes]] = []
        self.result = result or mesh_service.GeneratedMesh(stl(), 2, (30.06, 30.06, 227.06), "0.1mm,0.2rad")

    def __call__(self, base_url: str, step: bytes) -> mesh_service.GeneratedMesh:
        assert not self.session.in_transaction(), "a DB transaction is open during the cad-mcp call"
        self.calls.append((base_url, step))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def design(client: TestClient, session: Session, fake_storage: FakeStorage) -> dict[str, Any]:
    make_published_item(
        session, ItemKind.mcp_server, "cad_mcp",
        {"transport": "streamable-http", "url": CAD_URL, "declared_tools": ["export_step_iges"]},
    )  # fmt: skip
    body = fake_storage.make_export("meshy")
    r = client.post("/api/v1/designs/ingest", json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    step = next(a for a in body["artifacts"] if a["kind"] == "step")
    return {"id": out["design_id"], "version": out["version"], "step": step}


def mesh_url(design: dict[str, Any], version: int | None = None) -> str:
    return f"/api/v1/designs/{design['id']}/versions/{version or design['version']}/mesh"


def mesh_events(session: Session) -> list[AuditEvent]:
    return list(session.scalars(select(AuditEvent).where(AuditEvent.event_type == "design.mesh.generated")))


def test_first_request_generates_and_caches_then_hits_the_cache(
    client: TestClient, session: Session, fake_storage: FakeStorage, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cad = FakeCad(session)
    monkeypatch.setattr(mesh_service, "request_mesh", cad)
    artifacts_before = session.scalar(select(func.count()).select_from(Artifact))

    first = client.get(mesh_url(design))
    assert first.status_code == 200, first.text
    assert first.headers["content-type"] == "model/stl"
    assert first.headers["x-mesh-cache"] == "miss"
    assert first.headers["cache-control"] == "public, max-age=86400"
    assert first.content == stl()
    assert cad.calls == [("http://cad.test:8001", fake_storage.objects[design["step"]["object_key"]])]

    key = f"meshes/{design['step']['artifact_id']}/t0.1-a0.2.stl"
    assert fake_storage.objects[key] == stl() and fake_storage.content_types[key] == "model/stl"
    events = mesh_events(session)
    assert len(events) == 1
    event = events[0]
    assert event.subject_type == "design_version" and event.inputs["version"] == design["version"]
    assert event.inputs["step_artifact_id"] == design["step"]["artifact_id"]
    assert event.output["object_key"] == key and event.output["triangles"] == 2
    assert event.output["bbox_mm"] == [30.06, 30.06, 227.06]
    assert first.headers["etag"] == f'"{event.output["sha256"]}"'

    second = client.get(mesh_url(design))
    assert second.status_code == 200 and second.headers["x-mesh-cache"] == "hit"
    assert second.content == first.content and second.headers["etag"] == first.headers["etag"]
    assert len(cad.calls) == 1, "a cache hit must not call cad-mcp"
    assert len(mesh_events(session)) == 1, "a cache hit is not audited"

    # Not an artifact: the version still has exactly its STEP and IGES.
    assert session.scalar(select(func.count()).select_from(Artifact)) == artifacts_before
    version = client.get(f"/api/v1/designs/{design['id']}/versions/{design['version']}").json()
    assert sorted(a["kind"] for a in version["artifacts"]) == ["iges", "step"]
    assert client.get("/api/v1/audit/verify").json()["ok"] is True


def test_unknown_design_and_version_are_404(
    client: TestClient, session: Session, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cad = FakeCad(session)
    monkeypatch.setattr(mesh_service, "request_mesh", cad)
    r = client.get(f"/api/v1/designs/{uuid.uuid4()}/versions/1/mesh")
    assert r.status_code == 404 and "not found" in r.json()["detail"].lower()
    r = client.get(mesh_url(design, 99))
    assert r.status_code == 404 and "no version 99" in r.json()["detail"]
    assert client.get("/api/v1/designs/not-a-uuid/versions/1/mesh").status_code == 422
    assert cad.calls == []


def test_missing_step_object_is_404(
    client: TestClient, session: Session, fake_storage: FakeStorage, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mesh_service, "request_mesh", FakeCad(session))
    del fake_storage.objects[design["step"]["object_key"]]
    r = client.get(mesh_url(design))
    assert r.status_code == 404 and "missing from storage" in r.json()["detail"]


def test_cad_mcp_unreachable_is_503_and_caches_and_audits_nothing(
    client: TestClient, session: Session, fake_storage: FakeStorage, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real client against a port nothing listens on.
    monkeypatch.setattr(mesh_service, "_cad_base_url", lambda _session: "http://127.0.0.1:1")
    r = client.get(mesh_url(design))
    assert r.status_code == 503
    assert r.json()["detail"].startswith("The CAD service (cad-mcp) is unreachable: ConnectError")
    assert not [k for k in fake_storage.objects if k.startswith("meshes/")]
    assert mesh_events(session) == []


def test_no_published_cad_mcp_is_503(
    client: TestClient, session: Session, fake_storage: FakeStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = fake_storage.make_export("lonely")
    out = client.post("/api/v1/designs/ingest", json=body).json()
    r = client.get(f"/api/v1/designs/{out['design_id']}/versions/{out['version']}/mesh")
    assert r.status_code == 503 and "No published 'cad_mcp'" in r.json()["detail"]


def test_rejected_file_and_tessellation_mismatch_are_502(
    client: TestClient, session: Session, fake_storage: FakeStorage, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mesh_service, "request_mesh", FakeCad(session, mesh_service.CadMeshRejected("the STEP file contains no solid")))
    r = client.get(mesh_url(design))
    assert r.status_code == 502 and "contains no solid" in r.json()["detail"]

    other = mesh_service.GeneratedMesh(stl(), 2, (1.0, 1.0, 1.0), "0.5mm,0.5rad")
    monkeypatch.setattr(mesh_service, "request_mesh", FakeCad(session, other))
    r = client.get(mesh_url(design))
    assert r.status_code == 502 and "expects 0.1mm,0.2rad" in r.json()["detail"]
    assert not [k for k in fake_storage.objects if k.startswith("meshes/")]
    assert mesh_events(session) == []


def test_storage_outage_is_503(
    client: TestClient, session: Session, fake_storage: FakeStorage, design: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cad = FakeCad(session)
    monkeypatch.setattr(mesh_service, "request_mesh", cad)
    fake_storage.unavailable = True
    r = client.get(mesh_url(design))
    assert r.status_code == 503 and "Object storage is unavailable" in r.json()["detail"]
    assert cad.calls == []


def _reply(status: int, content: bytes = b"", headers: dict[str, str] | None = None, json: Any = None) -> httpx.Response:
    request = httpx.Request("POST", "http://cad.test:8001/mesh")
    if json is not None:
        return httpx.Response(status, json=json, request=request)
    return httpx.Response(status, content=content, headers=headers or {}, request=request)


def test_request_mesh_reads_cad_mcps_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, Any] = {}

    def post(url: str, **kw: Any) -> httpx.Response:
        sent.update(url=url, **kw)
        return _reply(200, stl(3), {
            "x-mesh-triangles": "3", "x-mesh-bbox-mm": "30.058818,30.058818,227.056518", "x-mesh-tolerance": "0.1mm,0.2rad",
        })  # fmt: skip

    monkeypatch.setattr(mesh_service.httpx, "post", post)
    mesh = mesh_service.request_mesh("http://cad.test:8001", b"ISO-10303-21;")
    assert sent["url"] == "http://cad.test:8001/mesh" and sent["content"] == b"ISO-10303-21;"
    assert mesh.triangles == 3 and mesh.bbox_mm == (30.058818, 30.058818, 227.056518)
    assert mesh.content == stl(3) and mesh.tessellation == "0.1mm,0.2rad"


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (_reply(422, json={"detail": "the STEP file contains no solid"}), mesh_service.CadMeshRejected),
        (_reply(413, json={"detail": "too large"}), mesh_service.CadMeshRejected),
        (_reply(500, b"boom"), mesh_service.CadMeshUnavailable),
        (_reply(200, stl()), mesh_service.CadMeshUnavailable),  # no mesh headers
    ],
)
def test_request_mesh_errors(monkeypatch: pytest.MonkeyPatch, reply: httpx.Response, error: type[Exception]) -> None:
    monkeypatch.setattr(mesh_service.httpx, "post", lambda url, **kw: reply)
    with pytest.raises(error):
        mesh_service.request_mesh("http://cad.test:8001", b"x")
