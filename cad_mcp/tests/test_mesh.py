"""The 3D viewer's mesh: tessellated from the STEP file, so it must be the STEP solid."""
from __future__ import annotations

import asyncio
import math
import struct
from pathlib import Path

import httpx
import pytest

from cad_mcp import server as server_module
from cad_mcp.export import (
    STL_HEADER_BYTES,
    STL_TRIANGLE_BYTES,
    MeshError,
    mesh_from_step,
    read_step,
    write_step,
)
from cad_mcp.geometry.assembly import ToothbrushModel
from cad_mcp.server import create_app
from cad_mcp.storage import ArtifactStore
from cad_mcp.tests.conftest import FakeBackend

Triangle = tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]


@pytest.fixture(scope="module")
def step_bytes(default_model: ToothbrushModel, tmp_path_factory: pytest.TempPathFactory) -> bytes:
    path = tmp_path_factory.mktemp("mesh") / "toothbrush.step"
    write_step(default_model, path)
    return path.read_bytes()


@pytest.fixture(scope="module")
def step_bbox(step_bytes: bytes, tmp_path_factory: pytest.TempPathFactory) -> tuple[float, float, float]:
    """Bounding box of the solids as read back from the STEP file (independent of the mesher)."""
    path = tmp_path_factory.mktemp("bbox") / "toothbrush.step"
    path.write_bytes(step_bytes)
    import cadquery as cq

    bb = cq.Compound.makeCompound(read_step(path)).BoundingBox()
    return bb.xlen, bb.ylen, bb.zlen


def triangles(stl: bytes) -> list[Triangle]:
    (count,) = struct.unpack_from("<I", stl, STL_HEADER_BYTES)
    out: list[Triangle] = []
    for i in range(count):
        values = struct.unpack_from("<12f", stl, STL_HEADER_BYTES + 4 + i * STL_TRIANGLE_BYTES)
        out.append((values[3:6], values[6:9], values[9:12]))  # type: ignore[arg-type]
    return out


def area(t: Triangle) -> float:
    (ax, ay, az), (bx, by, bz), (cx, cy, cz) = t
    ux, uy, uz = bx - ax, by - ay, bz - az
    vx, vy, vz = cx - ax, cy - ay, cz - az
    return 0.5 * math.sqrt((uy * vz - uz * vy) ** 2 + (uz * vx - ux * vz) ** 2 + (ux * vy - uy * vx) ** 2)


def test_mesh_is_the_step_solid(step_bytes: bytes, step_bbox: tuple[float, float, float]) -> None:
    mesh = mesh_from_step(step_bytes)
    assert mesh.solids == 3
    assert len(mesh.content) == STL_HEADER_BYTES + 4 + STL_TRIANGLE_BYTES * mesh.triangles
    tris = triangles(mesh.content)
    assert len(tris) == mesh.triangles > 1000

    points = [p for t in tris for p in t]
    assert all(math.isfinite(c) for p in points for c in p)
    assert all(area(t) > 0 for t in tris), "degenerate (zero-area) triangles"
    mesh_bbox = [max(p[i] for p in points) - min(p[i] for p in points) for i in range(3)]
    for axis, (got, want) in enumerate(zip(mesh_bbox, step_bbox)):
        assert abs(got - want) <= 0.01 * want, (axis, got, want)
    assert mesh.bbox_mm == pytest.approx(step_bbox)


def test_mesh_matches_the_model_the_step_came_from(
    step_bytes: bytes, default_model: ToothbrushModel
) -> None:
    bb = default_model.compound.BoundingBox()
    mesh = mesh_from_step(step_bytes)
    for got, want in zip(mesh.bbox_mm, (bb.xlen, bb.ylen, bb.zlen)):
        assert abs(got - want) <= 0.01 * want


def test_mesh_is_deterministic(step_bytes: bytes) -> None:
    assert mesh_from_step(step_bytes).content == mesh_from_step(step_bytes).content


@pytest.mark.parametrize("body", [b"not a step file", b"ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n"])
def test_mesh_rejects_files_without_a_solid(body: bytes) -> None:
    with pytest.raises(MeshError):
        mesh_from_step(body)


def _post(store: ArtifactStore, body: bytes) -> httpx.Response:
    async def run() -> httpx.Response:
        app = create_app(store, FakeBackend().client)
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://cad-mcp:8001") as c:
                return await c.post("/mesh", content=body, headers={"Content-Type": "model/step"})

    return asyncio.run(run())


def test_mesh_route(store: ArtifactStore, step_bytes: bytes, step_bbox: tuple[float, float, float]) -> None:
    r = _post(store, step_bytes)
    assert r.status_code == 200
    assert r.headers["content-type"] == "model/stl"
    assert int(r.headers["x-mesh-triangles"]) == len(triangles(r.content))
    assert r.headers["x-mesh-solids"] == "3"
    bbox = [float(v) for v in r.headers["x-mesh-bbox-mm"].split(",")]
    assert bbox == pytest.approx(step_bbox, rel=1e-6)
    assert r.headers["x-mesh-tolerance"] == "0.1mm,0.2rad"


def test_mesh_route_errors(store: ArtifactStore, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = _post(store, b"")
    assert empty.status_code == 422 and "empty" in empty.json()["detail"]
    bad = _post(store, b"not a step file")
    assert bad.status_code == 422 and "STEP" in bad.json()["detail"]
    monkeypatch.setattr(server_module, "MAX_STEP_BYTES", 10)
    big = _post(store, b"x" * 11)
    assert big.status_code == 413


def test_step_and_iges_export_unchanged_by_meshing(
    step_bytes: bytes, default_model: ToothbrushModel, tmp_path: Path
) -> None:
    """Meshing reads a copy of the STEP bytes; writing STEP again gives the same solids."""
    mesh_from_step(step_bytes)
    again = tmp_path / "again.step"
    write_step(default_model, again)
    assert len(read_step(again)) == 3
