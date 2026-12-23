from __future__ import annotations

import hashlib
import json

import pytest

from cad_mcp import export, service
from cad_mcp.export import RoundTripError, export_files
from cad_mcp.geometry.assembly import ToothbrushModel
from cad_mcp.spec import DesignSpec, InfeasibleSpecError
from cad_mcp.storage import ArtifactStore, StorageError
from cad_mcp.tests.conftest import FakeBackend, FakeS3


@pytest.mark.parametrize("seal", [{}, {"ipx7_required": False}])
def test_step_and_iges_round_trip(seal: dict) -> None:
    from cad_mcp.geometry.assembly import build_model

    files = export_files(build_model(DesignSpec(seal=seal)), "brush")
    assert [(f.kind, f.filename) for f in files] == [("step", "brush.step"), ("iges", "brush.iges")]
    for f in files:
        assert f.roundtrip.ok
        assert f.roundtrip.solids == 3
        assert f.roundtrip.volume_error_percent < 0.1


def test_file_formats(default_model: ToothbrushModel) -> None:
    step, iges = (f.content.decode() for f in export_files(default_model, "brush"))
    assert step.startswith("ISO-10303-21;")
    for part in ("handle_body", "end_cap", "brush_head"):
        assert f"'{part}'" in step
    assert iges.splitlines()[0].endswith("S0000001")


def test_export_uploads_two_artifacts_with_matching_meta(
    s3: FakeS3, store: ArtifactStore, backend: FakeBackend
) -> None:
    result = service.export_step_iges(DesignSpec(), "toothbrush", store, backend.client)

    assert len(result.artifacts) == 2
    expected = {a.object_key for a in result.artifacts}
    expected |= {f"artifacts/{a.artifact_id}/meta.json" for a in result.artifacts}
    assert set(s3.objects) == expected
    assert len({a.artifact_id for a in result.artifacts}) == 2
    for a in result.artifacts:
        body = s3.objects[a.object_key]["Body"]
        meta = json.loads(s3.objects[f"artifacts/{a.artifact_id}/meta.json"]["Body"])
        assert a.object_key == f"artifacts/{a.artifact_id}/toothbrush.{a.kind}"
        assert meta["sha256"] == a.sha256 == hashlib.sha256(body).hexdigest()
        assert meta["size_bytes"] == a.size_bytes == len(body) > 0
        assert meta["spec_sha256"] == result.spec_sha256 == DesignSpec().sha256()
        assert set(meta) == {
            "artifact_id",
            "kind",
            "filename",
            "sha256",
            "size_bytes",
            "content_type",
            "design_name",
            "spec_sha256",
            "created_at",
        }


@pytest.mark.parametrize("reader", ["read_step", "read_iges"])
def test_failed_round_trip_uploads_nothing(
    reader: str,
    s3: FakeS3,
    store: ArtifactStore,
    backend: FakeBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = getattr(export, reader)
    monkeypatch.setattr(export, reader, lambda path: real(path)[:2])
    with pytest.raises(RoundTripError, match=r"2 solid\(s\) \(expected 3\).*nothing was uploaded"):
        service.export_step_iges(DesignSpec(), "toothbrush", store, backend.client)
    assert s3.puts == 0 and not backend.requests


@pytest.mark.parametrize("failing_put", [1, 2, 3, 4])
def test_partial_upload_is_cleaned_up(failing_put: int, backend: FakeBackend) -> None:
    s3 = FakeS3(fail_on_put=failing_put)
    with pytest.raises(StorageError, match="artifact upload failed: minio went away"):
        service.export_step_iges(
            DesignSpec(), "toothbrush", ArtifactStore(s3, "cad-artifacts"), backend.client
        )
    assert s3.puts == failing_put
    assert s3.objects == {}
    assert not backend.requests


@pytest.mark.parametrize("name", ["", "../evil", "a/b", "a b", "x" * 65, "brush\n"])
def test_unsafe_design_names_are_rejected(
    name: str, s3: FakeS3, store: ArtifactStore, backend: FakeBackend
) -> None:
    with pytest.raises(InfeasibleSpecError, match="design_name"):
        service.export_step_iges(DesignSpec(), name, store, backend.client)
    assert s3.puts == 0


def test_ensure_bucket_accepts_an_existing_bucket(s3: FakeS3) -> None:
    ArtifactStore(s3, "cad-artifacts").ensure_bucket()
    ArtifactStore(s3, "cad-artifacts").ensure_bucket()
    assert s3.buckets == {"cad-artifacts"}


def test_background_bucket_setup_retries_until_minio_answers() -> None:
    class SlowS3(FakeS3):
        attempts = 0

        def create_bucket(self, Bucket: str) -> None:
            self.attempts += 1
            if self.attempts < 3:
                raise ConnectionError("not up yet")
            super().create_bucket(Bucket)

    s3 = SlowS3()
    thread = ArtifactStore(s3, "cad-artifacts").ensure_bucket_in_background(retry_seconds=0.01)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert s3.attempts == 3
    assert s3.buckets == {"cad-artifacts"}
