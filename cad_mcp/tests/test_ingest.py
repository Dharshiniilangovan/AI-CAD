from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from cad_mcp import demo, export, service
from cad_mcp.backend_client import BackendClient, BackendRejected, BackendUnavailable, error_message
from cad_mcp.config import DEFAULT_BACKEND_URL, backend_url
from cad_mcp.service import BackendIngestError
from cad_mcp.spec import DesignSpec, InfeasibleSpecError
from cad_mcp.storage import ArtifactStore
from cad_mcp.tests.conftest import FakeBackend, FakeS3
from cad_mcp.tests.test_server import error, ok

DESIGN = "11111111-2222-4333-8444-555555555555"
RUN = "66666666-7777-4888-9999-000000000000"


def export_default(store: ArtifactStore, backend: FakeBackend, **kwargs: Any) -> service.ExportResult:
    return service.export_step_iges(DesignSpec(), "toothbrush", store, backend.client, **kwargs)


def reject(status: int, detail: Any) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail})


# ------------------------------------------------------------------- payload


def test_payload_shape_and_headers(store: ArtifactStore, s3: FakeS3, backend: FakeBackend) -> None:
    result = export_default(store, backend)

    (request,) = backend.requests
    assert request.method == "POST"
    assert str(request.url) == "http://backend.test/api/v1/designs/ingest"
    assert request.headers["x-actor"] == "cad-mcp"
    assert request.headers["x-actor-type"] == "system"
    body = backend.bodies[0]
    assert set(body) == {
        "design_id", "design_name", "parent_version", "run_id", "spec", "spec_sha256",
        "metrics", "features", "mates", "roundtrip", "artifacts",
    }  # fmt: skip
    assert body["design_id"] is None and body["parent_version"] is None and body["run_id"] is None
    assert body["design_name"] == "toothbrush"
    assert body["spec"] == DesignSpec().model_dump(mode="json")
    assert body["spec_sha256"] == result.spec_sha256 == DesignSpec().sha256()
    assert set(body["metrics"]) >= {"parts", "assembly", "handle", "cavity", "head"}
    assert body["metrics"]["handle"]["min_wall_thickness_mm"] == pytest.approx(1.6)
    assert [f["type"] for f in body["features"]][:2] == ["handle", "neck"]
    assert len(body["mates"]) == 4
    assert set(body["roundtrip"]) == {"step", "iges"}
    assert all(rt["ok"] and rt["solids"] == 3 for rt in body["roundtrip"].values())

    assert [a["kind"] for a in body["artifacts"]] == ["step", "iges"]
    for posted, uploaded in zip(body["artifacts"], result.artifacts):
        assert set(posted) == {
            "artifact_id", "kind", "filename", "object_key", "sha256", "size_bytes", "content_type",
        }  # fmt: skip
        assert posted["artifact_id"] == uploaded.artifact_id
        assert posted["object_key"] == f"artifacts/{posted['artifact_id']}/{posted['filename']}"
        assert posted["object_key"] in s3.objects
        assert posted["size_bytes"] == len(s3.objects[posted["object_key"]]["Body"])
    assert [a["content_type"] for a in body["artifacts"]] == ["model/step", "model/iges"]


def test_design_id_parent_version_and_run_id_are_forwarded(
    store: ArtifactStore, backend: FakeBackend
) -> None:
    export_default(store, backend, design_id=DESIGN, parent_version=3, run_id=RUN)
    body = backend.bodies[0]
    assert (body["design_id"], body["parent_version"], body["run_id"]) == (DESIGN, 3, RUN)


def test_success_returns_design_id_version_and_created(
    store: ArtifactStore, backend: FakeBackend
) -> None:
    first = export_default(store, backend)
    assert uuid.UUID(first.design_id) and first.version == 1 and first.created is True
    second = export_default(store, backend, design_id=first.design_id, parent_version=1)
    assert (second.design_id, second.version) == (first.design_id, 2)


def test_a_replay_answer_is_passed_through(store: ArtifactStore, backend: FakeBackend) -> None:
    backend.responses.append(
        httpx.Response(200, json={"design_id": DESIGN, "version": 4, "created": False})
    )
    result = export_default(store, backend)
    assert (result.design_id, result.version, result.created) == (DESIGN, 4, False)


# -------------------------------------------------------------------- retries


@pytest.mark.parametrize(
    "first_failure",
    [
        reject(500, "boom"),
        reject(503, "starting"),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.ConnectTimeout("slower"),
    ],
)
def test_one_transient_failure_is_retried_once(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, first_failure: Any
) -> None:
    backend.responses.append(first_failure)
    result = export_default(store, backend)
    assert result.version == 1
    assert len(backend.requests) == 2 and backend.sleeps == [0.5]
    assert len(s3.objects) == 4  # nothing was deleted
    assert backend.bodies[0] == backend.bodies[1]  # the same payload is repeated


def test_two_failures_then_success_backs_off_0_5_then_1_5(
    store: ArtifactStore, backend: FakeBackend
) -> None:
    backend.responses += [httpx.ConnectError("refused"), reject(502, "bad gateway")]
    assert export_default(store, backend).version == 1
    assert len(backend.requests) == 3 and backend.sleeps == [0.5, 1.5]


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_4xx_is_not_retried_and_removes_the_uploaded_objects(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, status: int
) -> None:
    backend.responses.append(reject(status, "Design 1234 not found"))
    with pytest.raises(BackendIngestError) as caught:
        export_default(store, backend)
    message = str(caught.value)
    assert f"HTTP {status}" in message and "Design 1234 not found" in message
    assert "removed" in message
    assert len(backend.requests) == 1 and backend.sleeps == []
    assert s3.objects == {}  # both files and both meta.json were deleted


def test_4xx_leaves_objects_of_earlier_exports_alone(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend
) -> None:
    export_default(store, backend)
    kept = set(s3.objects)
    backend.responses.append(reject(409, "clash"))
    with pytest.raises(BackendIngestError):
        export_default(store, backend)
    assert set(s3.objects) == kept and len(kept) == 4


def test_4xx_cleanup_failure_is_reported(store: ArtifactStore, s3: FakeS3, backend: FakeBackend) -> None:
    backend.responses.append(reject(422, "nope"))

    def broken_delete(Bucket: str, Key: str) -> None:
        raise ConnectionError("minio went away")

    s3.delete_object = broken_delete  # type: ignore[method-assign]
    with pytest.raises(BackendIngestError, match="could not remove artifacts/"):
        export_default(store, backend)


@pytest.mark.parametrize(
    "failure", [reject(500, "boom"), httpx.ConnectError("refused"), httpx.ReadTimeout("slow")]
)
def test_exhausted_retries_keep_the_objects_and_list_the_artifact_ids(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, failure: Any
) -> None:
    backend.responses += [failure, failure, failure]
    with pytest.raises(BackendIngestError) as caught:
        export_default(store, backend)
    message = str(caught.value)
    assert message.startswith("backend ingest failed")
    assert "3 attempts" in message and "were kept" in message
    assert len(backend.requests) == 3 and backend.sleeps == [0.5, 1.5]
    assert len(s3.objects) == 4
    ids = {key.split("/")[1] for key in s3.objects}
    assert len(ids) == 2 and all(i in message for i in ids)
    assert "(step)" in message and "(iges)" in message


def test_a_redirect_is_neither_retried_nor_deleted(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend
) -> None:
    backend.responses.append(httpx.Response(302, headers={"location": "http://elsewhere/"}))
    with pytest.raises(BackendIngestError, match="unexpected HTTP 302"):
        export_default(store, backend)
    assert len(backend.requests) == 1 and len(s3.objects) == 4


# ------------------------------------------------------- nothing is called


def test_geometry_failure_never_reaches_the_backend(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def infeasible(spec: DesignSpec) -> None:
        raise InfeasibleSpecError("handle.wall_thickness_mm=20 is infeasible: test")

    monkeypatch.setattr(service, "_build", infeasible)
    with pytest.raises(InfeasibleSpecError, match="infeasible"):
        export_default(store, backend)
    assert s3.puts == 0 and not backend.requests


def test_failed_round_trip_never_reaches_the_backend(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export, "read_step", lambda path: [])
    with pytest.raises(export.RoundTripError):
        export_default(store, backend)
    assert s3.puts == 0 and not backend.requests


def test_failed_upload_never_reaches_the_backend(backend: FakeBackend) -> None:
    store = ArtifactStore(FakeS3(fail_on_put=2), "cad-artifacts")
    with pytest.raises(Exception, match="upload failed"):
        export_default(store, backend)
    assert not backend.requests


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"design_id": "not-a-uuid"}, "design_id='not-a-uuid' is invalid"),
        ({"run_id": "123"}, "run_id='123' is invalid"),
        ({"parent_version": 0}, "parent_version=0 is invalid"),
    ],
)
def test_bad_identifiers_are_rejected_before_anything_is_built(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend, kwargs: dict[str, Any], fragment: str
) -> None:
    with pytest.raises(InfeasibleSpecError, match=fragment):
        export_default(store, backend, **kwargs)
    assert s3.puts == 0 and not backend.requests


# ------------------------------------------------------- through the MCP tool


def test_tool_forwards_the_new_parameters_and_returns_the_design(
    store: ArtifactStore, backend: FakeBackend
) -> None:
    result = ok(
        store,
        "export_step_iges",
        {"spec": {}, "design_id": DESIGN, "parent_version": 1, "run_id": RUN},
        backend,
    )
    assert (result["design_id"], result["version"], result["created"]) == (DESIGN, 1, True)
    assert [a["kind"] for a in result["artifacts"]] == ["step", "iges"]
    body = backend.bodies[0]
    assert (body["design_id"], body["parent_version"], body["run_id"]) == (DESIGN, 1, RUN)


def test_tool_error_carries_the_backends_message(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend
) -> None:
    backend.responses.append(reject(404, f"Design {DESIGN} not found"))
    text = error(store, "export_step_iges", {"spec": {}, "design_id": DESIGN}, backend)
    assert f"Design {DESIGN} not found" in text and "HTTP 404" in text
    assert s3.objects == {}


def test_tool_error_for_an_unreachable_backend_lists_the_kept_artifacts(
    store: ArtifactStore, s3: FakeS3, backend: FakeBackend
) -> None:
    backend.responses += [httpx.ConnectError("refused")] * 3
    text = error(store, "export_step_iges", {"spec": {}}, backend)
    assert "backend ingest failed" in text and "were kept" in text
    assert all(key.split("/")[1] in text for key in s3.objects)


def test_tool_rejects_a_malformed_design_id(store: ArtifactStore, backend: FakeBackend) -> None:
    text = error(store, "export_step_iges", {"spec": {}, "design_id": "x"}, backend)
    assert "design_id='x' is invalid" in text and not backend.requests


# ------------------------------------------------------ client and settings


def test_error_message_formats() -> None:
    assert error_message(reject(409, "clash")) == "clash"
    validation = reject(
        422,
        [
            {"loc": ["body", "artifacts", 0, "sha256"], "msg": "String should match pattern"},
            {"loc": ["body", "spec"], "msg": "Field required"},
        ],
    )
    assert error_message(validation) == (
        "artifacts.0.sha256: String should match pattern; spec: Field required"
    )
    assert error_message(httpx.Response(502, text="<html>bad gateway</html>")) == "<html>bad gateway</html>"
    assert error_message(httpx.Response(500)) == "HTTP 500"


def test_client_raises_typed_errors() -> None:
    def client(handler: Any) -> BackendClient:
        return BackendClient("http://b/", transport=httpx.MockTransport(handler), sleep=lambda s: None)

    with pytest.raises(BackendRejected) as rejected:
        client(lambda r: reject(422, "bad")).ingest({})
    assert rejected.value.status == 422 and str(rejected.value) == "bad"
    with pytest.raises(BackendUnavailable) as unavailable:
        client(lambda r: reject(500, "x")).ingest({})
    assert unavailable.value.attempts == 3
    seen: list[str] = []
    client(lambda r: (seen.append(str(r.url)), httpx.Response(201, json={"ok": 1}))[1]).ingest({})
    assert seen == ["http://b/api/v1/designs/ingest"]  # a trailing slash in the base URL is fine


def test_backend_url_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BACKEND_URL", raising=False)
    assert backend_url() == DEFAULT_BACKEND_URL == "http://backend:8000"
    monkeypatch.setenv("BACKEND_URL", "http://example:9")
    assert backend_url() == "http://example:9"
    monkeypatch.setenv("BACKEND_URL", "  ")
    assert backend_url() == DEFAULT_BACKEND_URL


# ----------------------------------------------------------------------- demo


def test_demo_arguments_and_summary(capsys: pytest.CaptureFixture[str]) -> None:
    args = demo.parse_args(
        ["export-default", "--design-id", DESIGN, "--parent-version", "1", "--head-angle", "14"]
    )
    assert (args.design_id, args.parent_version) == (DESIGN, 1)
    assert demo.spec_from_args(args) == {"neck": {"head_angle_deg": 14.0}}
    assert demo.parse_args(["export-default"]).design_id is None

    from cad_mcp.geometry.assembly import build_model
    from cad_mcp.graph import build_mates
    from cad_mcp.metrics import measure

    model = build_model(DesignSpec())
    metrics = measure(model)
    artifact = {
        "artifact_id": "A1", "kind": "step", "object_key": "artifacts/A1/x.step",
        "sha256": "ab", "size_bytes": 1234,
    }  # fmt: skip
    demo.print_summary(
        {
            "design_id": DESIGN,
            "version": 2,
            "created": True,
            "spec_sha256": "s",
            "artifacts": [artifact],
            "roundtrip": {"step": {"ok": True, "solids": 3, "volume_error_percent": 0.0}},
            "metrics": json.loads(metrics.model_dump_json()),
            "mates": [m.model_dump(mode="json") for m in build_mates(model, metrics)],
        }
    )
    out = capsys.readouterr().out
    assert f"design_id: {DESIGN}" in out and "version: 2 (created=True)" in out
    assert "step  id=A1 size_bytes=1234" in out
