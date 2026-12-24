"""What each tool does, independent of MCP. The server module only adds the transport."""
from __future__ import annotations

import re
import threading
import uuid
from typing import Any

from OCP.Standard import Standard_Failure
from pydantic import BaseModel, Field, ValidationError

from cad_mcp.backend_client import BackendClient, BackendRejected, BackendUnavailable
from cad_mcp.export import CONTENT_TYPES, Mesh, RoundTrip, export_files, mesh_from_step
from cad_mcp.geometry.assembly import ToothbrushModel, build_model
from cad_mcp.graph import HANDLE_BODY_FEATURES, Feature, Mate, build_features, build_mates
from cad_mcp.metrics import (
    CavityMetrics,
    CouplingMetrics,
    HandleMetrics,
    HeadMetrics,
    Metrics,
    PartMetrics,
    Undercut,
    WaterIngressBoundary,
    measure,
)
from cad_mcp.spec import (
    BrushHeadSpec,
    CavitySpec,
    DesignSpec,
    HandleSpec,
    HeadCouplingSpec,
    InfeasibleSpecError,
    NeckSpec,
    SealSpec,
    readable_validation_error,
)
from cad_mcp.storage import Artifact, ArtifactStore

DESIGN_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"

# OpenCascade keeps global state (e.g. IGES settings), so builds run one at a time.
_occ_lock = threading.Lock()


class ModellingError(RuntimeError):
    """The geometry kernel failed on input that passed the feasibility checks."""


class _PartialResult(BaseModel):
    assumed_defaults: dict[str, dict[str, Any]] = Field(
        description="Spec sections this tool does not take as input, with the values it used"
    )


class HandleResult(_PartialResult):
    part: PartMetrics
    handle: HandleMetrics
    cavity: CavityMetrics
    features: list[Feature]


class HeadCouplingResult(_PartialResult):
    coupling: CouplingMetrics
    head: HeadMetrics
    brush_head: PartMetrics
    features: list[Feature]
    mates: list[Mate]


class CavityResult(_PartialResult):
    cavity: CavityMetrics
    fits_inside_body: bool
    features: list[Feature]


class SealGrooveResult(_PartialResult):
    water_ingress_boundaries: list[WaterIngressBoundary]
    undercuts: list[Undercut]
    features: list[Feature]
    mates: list[Mate]


class BackendIngestError(RuntimeError):
    """The files are in storage but the backend did not (or may not have) registered them."""


class ExportResult(BaseModel):
    design_id: str
    version: int
    created: bool
    artifacts: list[Artifact]
    metrics: Metrics
    features: list[Feature]
    mates: list[Mate]
    roundtrip: dict[str, RoundTrip]
    spec_sha256: str


def _complete_spec(**given: BaseModel) -> tuple[DesignSpec, dict[str, dict[str, Any]]]:
    """Fill the sections a tool does not receive with defaults, and say which ones."""
    assumed = [name for name in DesignSpec.model_fields if name not in given]
    try:
        spec = DesignSpec(**given)
    except ValidationError as exc:
        raise InfeasibleSpecError(
            f"{readable_validation_error(exc)} (this tool assumed the default "
            f"{', '.join(assumed)}; use export_step_iges to set every section)"
        ) from exc
    return spec, {name: getattr(spec, name).model_dump() for name in assumed}


def _build(spec: DesignSpec) -> tuple[ToothbrushModel, Metrics, list[Feature], list[Mate]]:
    try:
        model = build_model(spec)
        metrics = measure(model)
        return model, metrics, build_features(model, metrics), build_mates(model, metrics)
    except InfeasibleSpecError:
        raise
    except (Standard_Failure, ValueError, RuntimeError) as exc:
        # The kernel can give up on near-degenerate shapes, e.g. a head angle just below 90.
        raise ModellingError(
            f"OpenCascade could not build or measure these dimensions ({exc}); they are probably "
            "near-degenerate, so change them slightly"
        ) from exc


def build_handle(handle: HandleSpec, neck: NeckSpec, cavity: CavitySpec) -> HandleResult:
    spec, assumed = _complete_spec(handle=handle, neck=neck, cavity=cavity)
    with _occ_lock:
        _, metrics, features, _ = _build(spec)
    return HandleResult(
        part=metrics.parts["handle_body"],
        handle=metrics.handle,
        cavity=metrics.cavity,
        features=[f for f in features if f.name in HANDLE_BODY_FEATURES],
        assumed_defaults=assumed,
    )


def build_head_coupling(
    head_coupling: HeadCouplingSpec, brush_head: BrushHeadSpec, neck: NeckSpec
) -> HeadCouplingResult:
    spec, assumed = _complete_spec(head_coupling=head_coupling, brush_head=brush_head, neck=neck)
    with _occ_lock:
        _, metrics, features, mates = _build(spec)
    return HeadCouplingResult(
        coupling=metrics.coupling,
        head=metrics.head,
        brush_head=metrics.parts["brush_head"],
        features=[f for f in features if f.type in ("boss", "socket", "brush_head")],
        mates=[m for m in mates if m.a == "brush_head.stem"],
        assumed_defaults=assumed,
    )


def build_cavity(cavity: CavitySpec, handle: HandleSpec) -> CavityResult:
    spec, assumed = _complete_spec(cavity=cavity, handle=handle)
    with _occ_lock:
        _, metrics, features, _ = _build(spec)
    return CavityResult(
        cavity=metrics.cavity,
        fits_inside_body=metrics.cavity.fits_inside_body,
        features=[f for f in features if f.type == "cavity"],
        assumed_defaults=assumed,
    )


def build_seal_groove(
    seal: SealSpec, handle: HandleSpec, head_coupling: HeadCouplingSpec
) -> SealGrooveResult:
    spec, assumed = _complete_spec(seal=seal, handle=handle, head_coupling=head_coupling)
    with _occ_lock:
        _, metrics, features, mates = _build(spec)
    return SealGrooveResult(
        water_ingress_boundaries=metrics.seal.water_ingress_boundaries,
        undercuts=metrics.undercuts,
        features=[f for f in features if f.type == "seal_groove"],
        mates=[m for m in mates if m.kind == "seal"],
        assumed_defaults=assumed,
    )


def mesh_step(step: bytes) -> Mesh:
    """Binary STL of a stored STEP file, for the UI viewer. Stores nothing, registers nothing."""
    with _occ_lock:
        return mesh_from_step(step)


def _check_uuid(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise InfeasibleSpecError(f"{name}={value!r} is invalid: it must be a UUID") from None


def export_step_iges(
    spec: DesignSpec,
    design_name: str,
    store: ArtifactStore,
    backend: BackendClient,
    *,
    design_id: str | None = None,
    parent_version: int | None = None,
    run_id: str | None = None,
) -> ExportResult:
    """Build, measure, write, re-import, upload, then register the export with the backend.

    Nothing is uploaded unless the geometry and both round trips are fine, and the backend is
    only called once the upload succeeded."""
    if not re.fullmatch(DESIGN_NAME_PATTERN, design_name):
        raise InfeasibleSpecError(
            f"design_name={design_name!r} is invalid: use 1-64 letters, digits, '-' or '_', "
            "starting with a letter or digit"
        )
    design_id = _check_uuid("design_id", design_id)
    run_id = _check_uuid("run_id", run_id)
    if parent_version is not None and parent_version < 1:
        raise InfeasibleSpecError(f"parent_version={parent_version} is invalid: it must be >= 1")

    with _occ_lock:
        model, metrics, features, mates = _build(spec)
        files = export_files(model, design_name)
    spec_sha256 = spec.sha256()
    artifacts = store.upload(files, design_name, spec_sha256)
    roundtrip = {f.kind: f.roundtrip for f in files}

    payload = {
        "design_id": design_id,
        "design_name": design_name,
        "parent_version": parent_version,
        "run_id": run_id,
        "spec": spec.model_dump(mode="json"),
        "spec_sha256": spec_sha256,
        "metrics": metrics.model_dump(mode="json"),
        "features": [f.model_dump(mode="json") for f in features],
        "mates": [m.model_dump(mode="json") for m in mates],
        "roundtrip": {kind: rt.model_dump(mode="json") for kind, rt in roundtrip.items()},
        "artifacts": [
            {**a.model_dump(mode="json"), "content_type": CONTENT_TYPES[a.kind]} for a in artifacts
        ],
    }
    registered = _register(backend, store, payload, artifacts)
    return ExportResult(
        design_id=str(registered["design_id"]),
        version=int(registered["version"]),
        created=bool(registered.get("created", True)),
        artifacts=artifacts,
        metrics=metrics,
        features=features,
        mates=mates,
        roundtrip=roundtrip,
        spec_sha256=spec_sha256,
    )


def _register(
    backend: BackendClient,
    store: ArtifactStore,
    payload: dict[str, Any],
    artifacts: list[Artifact],
) -> dict[str, Any]:
    try:
        return backend.ingest(payload)
    except BackendRejected as exc:
        # Definitive: the files will never be registered, so do not leave them behind.
        leftovers = store.remove_artifacts(artifacts)
        note = (
            f"; could not remove {', '.join(leftovers)}"
            if leftovers
            else "; the uploaded files were removed"
        )
        raise BackendIngestError(f"the backend rejected the export (HTTP {exc.status}): {exc}{note}") from exc
    except BackendUnavailable as exc:
        # Ambiguous: the ingest may have succeeded, and it is idempotent, so keep everything.
        listed = ", ".join(f"{a.artifact_id} ({a.kind})" for a in artifacts)
        raise BackendIngestError(
            f"backend ingest failed: {exc}. The files were uploaded and were kept; the export may "
            f"or may not be registered. Uploaded artifact ids: {listed}"
        ) from exc
