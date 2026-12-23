from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import cadquery as cq
import httpx
import pytest
from mcp import Client

from cad_mcp import demo, export, service
from cad_mcp.server import create_app, create_server
from cad_mcp.storage import ArtifactStore
from cad_mcp.tests.conftest import FakeBackend, FakeS3

TOOLS = {
    "build_handle",
    "build_head_coupling",
    "build_cavity",
    "build_seal_groove",
    "export_step_iges",
}


def call(
    store: ArtifactStore,
    name: str,
    arguments: dict[str, Any],
    backend: FakeBackend | None = None,
) -> Any:
    deps = (backend or FakeBackend()).client

    async def run() -> Any:
        async with Client(create_server(store, deps)) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(run())


def ok(
    store: ArtifactStore,
    name: str,
    arguments: dict[str, Any],
    backend: FakeBackend | None = None,
) -> dict[str, Any]:
    result = call(store, name, arguments, backend)
    assert not result.is_error, result.content
    return result.structured_content


def error(
    store: ArtifactStore,
    name: str,
    arguments: dict[str, Any],
    backend: FakeBackend | None = None,
) -> str:
    result = call(store, name, arguments, backend)
    assert result.is_error
    return result.content[0].text


def test_exactly_the_five_tools(store: ArtifactStore) -> None:
    async def names() -> list[str]:
        async with Client(create_server(store, FakeBackend().client)) as client:
            return [t.name for t in (await client.list_tools()).tools]

    listed = asyncio.run(names())
    assert len(listed) == 5
    assert set(listed) == TOOLS


def test_build_handle(store: ArtifactStore, s3: FakeS3) -> None:
    result = ok(store, "build_handle", {"handle": {}, "neck": {}, "cavity": {}})
    assert result["part"]["is_valid"]
    assert result["handle"]["min_wall_thickness_mm"] == pytest.approx(1.6)
    assert {f["type"] for f in result["features"]} == {
        "handle",
        "neck",
        "boss",
        "socket",
        "cavity",
        "seal_groove",
    }
    assert set(result["assumed_defaults"]) == {"head_coupling", "brush_head", "seal"}
    assert s3.puts == 0


def test_build_head_coupling(store: ArtifactStore) -> None:
    result = ok(
        store,
        "build_head_coupling",
        {"head_coupling": {}, "brush_head": {}, "neck": {"head_angle_deg": 15}},
    )
    assert result["coupling"]["diametral_clearance_mm"] == pytest.approx(0.2)
    assert result["head"]["head_angle_deg"] == pytest.approx(15)
    assert [m["kind"] for m in result["mates"]] == ["insert"]
    assert set(result["assumed_defaults"]) == {"handle", "cavity", "seal"}


def test_build_cavity(store: ArtifactStore) -> None:
    result = ok(store, "build_cavity", {"cavity": {"radial_clearance_mm": 0.65}, "handle": {}})
    assert result["fits_inside_body"] is True
    assert result["cavity"]["margin_percent"] == pytest.approx(20.8, abs=0.1)
    assert set(result["assumed_defaults"]) == {"neck", "head_coupling", "brush_head", "seal"}


def test_build_seal_groove(store: ArtifactStore) -> None:
    result = ok(
        store,
        "build_seal_groove",
        {"seal": {"groove_at_coupling": False}, "handle": {}, "head_coupling": {}},
    )
    present = {b["name"]: b["groove_present"] for b in result["water_ingress_boundaries"]}
    assert present == {"end_cap_joint": True, "coupling_shaft": False}
    assert [u["feature"] for u in result["undercuts"]] == ["end_cap_o_ring_groove"]
    assert result["assumed_defaults"]["neck"]["boss_diameter_mm"] == 12


def test_infeasible_spec_is_a_readable_tool_error(store: ArtifactStore, s3: FakeS3) -> None:
    text = error(store, "export_step_iges", {"spec": {"handle": {"wall_thickness_mm": 20}}})
    assert "handle.wall_thickness_mm=20 is infeasible" in text
    assert "3.71" in text
    assert "pydantic" not in text
    assert s3.puts == 0


def test_infeasible_against_an_assumed_default_says_so(store: ArtifactStore) -> None:
    text = error(
        store, "build_handle", {"handle": {}, "neck": {"boss_length_mm": 10}, "cavity": {}}
    )
    assert "head_coupling.socket_depth_mm=12 is infeasible" in text
    assert "assumed the default head_coupling, brush_head, seal" in text


def test_round_trip_and_upload_failures_are_tool_errors(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = ArtifactStore(FakeS3(fail_on_put=1), "cad-artifacts")
    assert "artifact upload failed" in error(broken, "export_step_iges", {"spec": {}}, backend)
    monkeypatch.setattr(export, "read_iges", lambda path: [])
    assert "iges round trip failed" in error(store, "export_step_iges", {"spec": {}}, backend)
    assert s3.puts == 0 and not backend.requests


def test_kernel_failure_is_a_readable_tool_error(
    store: ArtifactStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_: Any) -> None:
        raise ValueError("Null TopoDS_Shape object")

    monkeypatch.setattr(service, "build_model", fail)
    text = error(store, "export_step_iges", {"spec": {}})
    assert "OpenCascade could not build or measure these dimensions" in text


def test_health_and_host_check(store: ArtifactStore) -> None:
    async def run() -> None:
        app = create_app(store, FakeBackend().client)
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://cad-mcp:8001") as c:
                health = await c.get("/health")
                assert health.json() == {"status": "ok", "cadquery": cq.__version__}
                rebound = await c.post("/mcp", json={}, headers={"Host": "evil.example"})
                assert rebound.status_code == 421

    asyncio.run(run())


@pytest.fixture(scope="module")
def server_without_minio() -> Iterator[str]:
    """A real server process whose MinIO endpoint refuses connections."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        **os.environ,
        "MINIO_ENDPOINT": "http://127.0.0.1:1",
        "BACKEND_URL": "http://127.0.0.1:1",
        "MCP_PORT": str(port),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "cad_mcp.server"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                httpx.get(f"{base}/health", timeout=2).raise_for_status()
                break
            except httpx.TransportError:
                assert process.poll() is None, "server exited"
                assert time.monotonic() < deadline, "server did not start"
                time.sleep(0.1)
        yield base
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_server_starts_without_minio_and_export_fails_clearly(
    server_without_minio: str, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"{server_without_minio}/mcp"
    assert demo.main(["list-tools", "--url", url]) == 0
    assert set(capsys.readouterr().out.split()) == TOOLS
    assert demo.main(["export-default", "--url", url]) == 1
    captured = capsys.readouterr()
    assert "artifact upload failed" in captured.err
    assert captured.out == ""


def test_demo_reports_an_unreachable_server(capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["--url", "http://127.0.0.1:1/mcp", "list-tools"]) == 2
    assert "could not talk to http://127.0.0.1:1/mcp" in capsys.readouterr().err
