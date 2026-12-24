"""The 3D viewer's mesh of a design version: a binary STL tessellated by cad-mcp from the version's
stored STEP file, generated on first request and cached in MinIO.

The cache object is not an artifact (no `artifacts` row): a version keeps exactly its STEP and
IGES artifacts. The key names the immutable STEP artifact and the tessellation, so a cached mesh
never goes stale. One `design.mesh.generated` audit event is recorded per generation; cache hits
are reads and are not audited."""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.orm import Session

from app import storage
from app.audit import events as ev
from app.models.enums import ArtifactKind, ItemKind, ItemStatus
from app.services import audit_service, design_service, registry_service
from app.services.audit_service import Actor
from app.services.errors import BadGateway, NotFound, Unavailable

CAD_SERVER = "cad_mcp"  # the registry item that says where cad-mcp is (as for the orchestrator)
MESH_PATH = "/mesh"
STL_CONTENT_TYPE = "model/stl"
# Must match cad-mcp's fixed tessellation (cad_mcp/export.py); checked on every generation.
TESSELLATION = "0.1mm,0.2rad"
TESSELLATION_TAG = "t0.1-a0.2"
MAX_STEP_BYTES = 50 * 1024 * 1024
MAX_MESH_BYTES = 200 * 1024 * 1024
CAD_TIMEOUT_SECONDS = 120.0
CONNECT_TIMEOUT_SECONDS = 5.0

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


@dataclass(frozen=True)
class GeneratedMesh:
    content: bytes
    triangles: int
    bbox_mm: tuple[float, float, float]
    tessellation: str


@dataclass(frozen=True)
class MeshFile:
    content: bytes
    sha256: str
    cache: str  # "hit" or "miss"


class CadMeshUnavailable(Exception):
    """cad-mcp could not be reached or failed on its side."""


class CadMeshRejected(Exception):
    """cad-mcp answered that the file cannot be meshed."""


def mesh_key(step_artifact_id: uuid.UUID) -> str:
    return f"meshes/{step_artifact_id}/{TESSELLATION_TAG}.stl"


def request_mesh(base_url: str, step: bytes) -> GeneratedMesh:
    """POST the STEP file to cad-mcp's /mesh and return the STL it sends back."""
    try:
        response = httpx.post(
            base_url + MESH_PATH,
            content=step,
            headers={"Content-Type": "model/step", "Accept": STL_CONTENT_TYPE},
            timeout=httpx.Timeout(CAD_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        )
    except httpx.HTTPError as exc:
        raise CadMeshUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if response.status_code in (413, 422):
        try:
            detail = str(response.json().get("detail", response.text))
        except ValueError:
            detail = response.text[:300]
        raise CadMeshRejected(detail)
    if response.status_code != 200:
        raise CadMeshUnavailable(f"HTTP {response.status_code}: {response.text[:300]}")
    try:
        bbox = tuple(float(v) for v in response.headers["x-mesh-bbox-mm"].split(","))
        triangles = int(response.headers["x-mesh-triangles"])
        tessellation = response.headers["x-mesh-tolerance"]
    except (KeyError, ValueError) as exc:
        raise CadMeshUnavailable(f"the reply lacks the mesh headers ({exc})") from exc
    if len(bbox) != 3:
        raise CadMeshUnavailable("the reply's bounding box does not have three lengths")
    return GeneratedMesh(response.content, triangles, (bbox[0], bbox[1], bbox[2]), tessellation)


def _cad_base_url(session: Session) -> str:
    """scheme://host:port of the published cad_mcp server in the registry (its URL ends in /mcp)."""
    item = registry_service.find_item(session, ItemKind.mcp_server, CAD_SERVER)
    versions = [] if item is None else registry_service.list_versions(session, item)
    published = [v for v in versions if v.status == ItemStatus.published]
    if not published:
        raise Unavailable(f"No published '{CAD_SERVER}' MCP server in the registry, so no mesh can be made")
    parts = urlsplit(str(published[-1].spec["url"]))
    return f"{parts.scheme}://{parts.netloc}"


def _key_lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _read_cached(key: str) -> bytes | None:
    try:
        return storage.read_object(key, MAX_MESH_BYTES)
    except storage.ObjectNotFound:
        return None
    except (ClientError, BotoCoreError) as exc:
        raise Unavailable(f"Object storage is unavailable: {exc}") from exc


def get_mesh(session: Session, design_id: uuid.UUID, version: int, actor: Actor) -> MeshFile:
    """The version's mesh from the cache, or generated now. Commits the session before calling
    cad-mcp, so no transaction (and no lock) is held during the slow call."""
    row = design_service.get_version(session, design_id, version)  # 404s for design and version
    step = next((a for a in row.artifacts if a.kind == ArtifactKind.step), None)
    if step is None:
        raise NotFound(f"Design {design_id} version {version} has no STEP file, so there is no mesh")
    version_id, step_id, step_key, step_sha = row.id, step.id, step.object_key, step.sha256
    key = mesh_key(step_id)

    cached = _read_cached(key)
    if cached is not None:
        return MeshFile(cached, hashlib.sha256(cached).hexdigest(), "hit")

    base_url = _cad_base_url(session)
    session.commit()  # end the transaction: nothing below may hold it across the cad-mcp call

    with _key_lock(key):
        cached = _read_cached(key)  # another request may have made it while we waited
        if cached is not None:
            return MeshFile(cached, hashlib.sha256(cached).hexdigest(), "hit")
        try:
            step_bytes = storage.read_object(step_key, MAX_STEP_BYTES)
        except storage.ObjectNotFound:
            raise NotFound(
                f"The STEP file of design {design_id} version {version} ({step_key}) is missing from storage"
            ) from None
        except (ClientError, BotoCoreError) as exc:
            raise Unavailable(f"Object storage is unavailable: {exc}") from exc

        started = time.monotonic()
        try:
            mesh = request_mesh(base_url, step_bytes)
        except CadMeshUnavailable as exc:
            raise Unavailable(f"The CAD service (cad-mcp) is unreachable: {exc}") from exc
        except CadMeshRejected as exc:
            raise BadGateway(f"cad-mcp could not mesh the STEP file of version {version}: {exc}") from exc
        latency_ms = round((time.monotonic() - started) * 1000)
        if mesh.tessellation != TESSELLATION:
            raise BadGateway(
                f"cad-mcp tessellated with {mesh.tessellation}, the backend expects {TESSELLATION}: "
                "update both together"
            )

        sha256 = hashlib.sha256(mesh.content).hexdigest()
        try:
            storage.put_object(key, mesh.content, STL_CONTENT_TYPE)
        except (ClientError, BotoCoreError) as exc:
            raise Unavailable(f"Object storage is unavailable: {exc}") from exc

        audit_service.record(
            session,
            ev.DESIGN_MESH_GENERATED,
            actor,
            subject_type="design_version",
            subject_id=str(version_id),
            inputs={
                "design_id": str(design_id),
                "version": version,
                "step_artifact_id": str(step_id),
                "step_sha256": step_sha,
                "tessellation": mesh.tessellation,
            },
            output={
                "object_key": key,
                "sha256": sha256,
                "size_bytes": len(mesh.content),
                "triangles": mesh.triangles,
                "bbox_mm": list(mesh.bbox_mm),
                "latency_ms": latency_ms,
            },
        )
        session.commit()
        return MeshFile(mesh.content, sha256, "miss")
