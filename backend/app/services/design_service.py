"""Designs, their numbered versions and the artifacts (STEP/IGES files) of each version."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import storage
from app.audit import events as ev
from app.models.audit import Run
from app.models.design import Artifact, Design, DesignVersion
from app.models.enums import ArtifactKind
from app.schemas.designs import ArtifactIn, IngestIn
from app.services import audit_service, run_service
from app.services.audit_service import Actor
from app.services.errors import Conflict, Invalid, NotFound, Unavailable


@dataclass(frozen=True)
class IngestResult:
    version: DesignVersion
    created: bool


# ------------------------------------------------------------------ ingest


def ingest_export(session: Session, payload: IngestIn, actor: Actor) -> IngestResult:
    """Register one CAD export as the next version of a design.

    Order matters: replays are answered first (they need no further checks), then everything
    that can be refused without holding a lock (unknown design/run, objects missing from
    MinIO), then the short locked section that numbers and inserts the version, then audit."""
    replay = _find_replay(session, payload)
    if replay is not None:
        return IngestResult(replay, created=False)

    if payload.run_id is not None and session.get(Run, payload.run_id) is None:
        raise NotFound(f"Run {payload.run_id} not found")
    if payload.design_id is not None and session.get(Design, payload.design_id) is None:
        raise NotFound(f"Design {payload.design_id} not found")
    _verify_objects(payload.artifacts)

    try:
        with session.begin_nested():  # a lost race rolls back to here, not the whole request
            design, design_created = _lock_or_create_design(session, payload, actor)
            version = _insert_version(session, design, payload, actor)
    except IntegrityError:
        # Another request registered one of these artifacts between our check and insert.
        replay = _find_replay(session, payload)
        if replay is not None:
            return IngestResult(replay, created=False)
        raise

    _record_events(session, design, design_created, version, payload, actor)
    return IngestResult(version, created=True)


def _find_replay(session: Session, payload: IngestIn) -> DesignVersion | None:
    """The existing version this payload repeats, None if no artifact id is known yet.

    Raises Conflict when some ids are known but the payload is not an exact repeat."""
    ids = [a.artifact_id for a in payload.artifacts]
    known = list(session.scalars(select(Artifact).where(Artifact.id.in_(ids))))
    if not known:
        return None

    versions = {a.design_version_id for a in known}
    if len(versions) == 1:
        version = session.get(DesignVersion, next(iter(versions)))
        assert version is not None
        stored = {a.id: a for a in version.artifacts}
        if set(stored) == set(ids):
            for posted in payload.artifacts:
                have = stored[posted.artifact_id]
                if (have.sha256, have.size_bytes, have.kind) != (
                    posted.sha256,
                    posted.size_bytes,
                    posted.kind,
                ):
                    raise Conflict(
                        f"Artifact {posted.artifact_id} is already registered with different "
                        f"content (sha256/size/kind do not match)"
                    )
            if payload.design_id is not None and payload.design_id != version.design_id:
                raise Conflict(
                    f"These artifacts are already registered under design {version.design_id}, "
                    f"not {payload.design_id}"
                )
            return version

    clashing = ", ".join(sorted(str(a.id) for a in known))
    raise Conflict(
        f"Artifact id(s) already registered: {clashing}. A replay must repeat exactly the "
        f"artifact set of one existing version"
    )


def _verify_objects(artifacts: list[ArtifactIn]) -> None:
    """Every artifact must exist in MinIO with the stated size and a meta.json with its sha256."""
    problems: list[str] = []
    for a in artifacts:
        who = f"artifact {a.artifact_id}"
        try:
            head = storage.head_object(a.object_key)
            if not head["exists"]:
                problems.append(f"{who}: object {a.object_key} does not exist in storage")
                continue
            if head["size"] != a.size_bytes:
                problems.append(
                    f"{who}: size_bytes {a.size_bytes} does not match the stored object "
                    f"({head['size']} bytes)"
                )
            meta_key = f"artifacts/{a.artifact_id}/meta.json"
            try:
                meta = storage.read_json(meta_key)
            except storage.ObjectNotFound:
                problems.append(f"{who}: {meta_key} does not exist in storage")
                continue
            except ValueError as exc:
                problems.append(f"{who}: {meta_key} is not valid JSON ({exc})")
                continue
        except (ClientError, BotoCoreError) as exc:
            raise Unavailable(f"Object storage is unavailable while checking {who}: {exc}") from exc
        stored_sha = meta.get("sha256") if isinstance(meta, dict) else None
        if stored_sha != a.sha256:
            problems.append(
                f"{who}: sha256 {a.sha256} does not match the sha256 in {meta_key} ({stored_sha})"
            )
    if problems:
        raise Invalid("; ".join(problems))


def _lock_or_create_design(
    session: Session, payload: IngestIn, actor: Actor
) -> tuple[Design, bool]:
    if payload.design_id is None:
        design = Design(name=payload.design_name, created_by=actor.name)
        session.add(design)
        session.flush()
        return design, True
    # Serialises version numbering for this design: the next writer waits here.
    design = session.scalar(select(Design).where(Design.id == payload.design_id).with_for_update())
    if design is None:
        raise NotFound(f"Design {payload.design_id} not found")
    return design, False


def _insert_version(
    session: Session, design: Design, payload: IngestIn, actor: Actor
) -> DesignVersion:
    latest = session.scalar(
        select(func.max(DesignVersion.version)).where(DesignVersion.design_id == design.id)
    )
    number = (latest or 0) + 1
    if payload.parent_version is not None:
        parent = session.scalar(
            select(DesignVersion.id).where(
                DesignVersion.design_id == design.id,
                DesignVersion.version == payload.parent_version,
            )
        )
        if parent is None:
            raise Invalid(
                f"parent_version={payload.parent_version} does not exist for design {design.id}"
                + (f" (latest version is {latest})" if latest else " (it has no versions yet)")
            )
    version = DesignVersion(
        design_id=design.id,
        version=number,
        parent_version=payload.parent_version,
        spec=payload.spec,
        spec_sha256=payload.spec_sha256,
        metrics=payload.metrics,
        features=payload.features,
        mates=payload.mates,
        roundtrip=payload.roundtrip,
        run_id=payload.run_id,
        created_by=actor.name,
    )
    session.add(version)
    session.flush()
    order = list(ArtifactKind)
    for a in sorted(payload.artifacts, key=lambda a: order.index(a.kind)):
        session.add(
            Artifact(
                id=a.artifact_id,
                design_version_id=version.id,
                kind=a.kind,
                filename=a.filename,
                object_key=a.object_key,
                sha256=a.sha256,
                size_bytes=a.size_bytes,
                content_type=a.content_type,
            )
        )
    session.flush()
    session.refresh(version)
    return version


def metrics_summary(metrics: dict[str, Any]) -> dict[str, Any]:
    """The few numbers worth keeping in the audit trail (the full metrics are in the version)."""

    def dig(*path: str) -> Any:
        node: Any = metrics
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        return node

    parts = dig("parts")
    return {
        "total_volume_mm3": dig("assembly", "total_volume_mm3"),
        "min_wall_thickness_mm": dig("handle", "min_wall_thickness_mm"),
        "margin_percent": dig("cavity", "margin_percent"),
        "head_angle_deg": dig("head", "head_angle_deg"),
        "parts_valid": bool(parts)
        and isinstance(parts, dict)
        and all(isinstance(p, dict) and p.get("is_valid") is True for p in parts.values()),
    }


def _record_events(
    session: Session,
    design: Design,
    design_created: bool,
    version: DesignVersion,
    payload: IngestIn,
    actor: Actor,
) -> None:
    run_id = payload.run_id
    root = run_service.root_event_id(session, run_id) if run_id else None
    if design_created:
        audit_service.record(
            session,
            ev.DESIGN_CREATED,
            actor,
            run_id=run_id,
            parent_event_id=root,
            subject_type="design",
            subject_id=str(design.id),
            inputs={"name": design.name},
            output={"design_id": str(design.id)},
        )
    created = audit_service.record(
        session,
        ev.DESIGN_VERSION_CREATED,
        actor,
        run_id=run_id,
        parent_event_id=root,
        subject_type="design_version",
        subject_id=str(version.id),
        inputs={
            "design_id": str(design.id),
            "version": version.version,
            "parent_version": version.parent_version,
            "spec_sha256": version.spec_sha256,
        },
        output=metrics_summary(version.metrics),
    )
    for a in version.artifacts:
        audit_service.record(
            session,
            ev.ARTIFACT_REGISTERED,
            actor,
            run_id=run_id,
            parent_event_id=created.id,
            subject_type="artifact",
            subject_id=str(a.id),
            output={
                "kind": a.kind.value,
                "filename": a.filename,
                "sha256": a.sha256,
                "size_bytes": a.size_bytes,
            },
        )


# ------------------------------------------------------------------- query


def _design_rows(session: Session, where: Any = None, limit: int = 1, offset: int = 0):
    counts = (
        select(
            DesignVersion.design_id.label("design_id"),
            func.max(DesignVersion.version).label("latest"),
            func.count().label("n"),
        )
        .group_by(DesignVersion.design_id)
        .subquery()
    )
    q = (
        select(Design, counts.c.latest, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.design_id == Design.id)
        .order_by(Design.created_at.desc(), Design.id)
    )
    if where is not None:
        q = q.where(where)
    rows = session.execute(q.limit(limit).offset(offset)).all()
    return [
        {
            "id": d.id,
            "name": d.name,
            "created_by": d.created_by,
            "created_at": d.created_at,
            "latest_version": latest,
            "version_count": n,
        }
        for d, latest, n in rows
    ]


def list_designs(session: Session, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Newest first."""
    return _design_rows(session, limit=limit, offset=offset)


def get_design(session: Session, design_id: uuid.UUID) -> dict[str, Any]:
    rows = _design_rows(session, Design.id == design_id)
    if not rows:
        raise NotFound(f"Design {design_id} not found")
    return rows[0]


def list_versions(
    session: Session, design_id: uuid.UUID, limit: int = 50, offset: int = 0
) -> list[DesignVersion]:
    """Oldest first (version 1, 2, ...)."""
    get_design(session, design_id)
    q = (
        select(DesignVersion)
        .where(DesignVersion.design_id == design_id)
        .order_by(DesignVersion.version)
        .limit(limit)
        .offset(offset)
    )
    return list(session.scalars(q))


def get_version(session: Session, design_id: uuid.UUID, version: int) -> DesignVersion:
    found = session.scalar(
        select(DesignVersion).where(
            DesignVersion.design_id == design_id, DesignVersion.version == version
        )
    )
    if found is None:
        get_design(session, design_id)  # 404 for the design first
        raise NotFound(f"Design {design_id} has no version {version}")
    return found


def get_artifact(session: Session, artifact_id: uuid.UUID) -> Artifact:
    artifact = session.get(Artifact, artifact_id)
    if artifact is None:
        raise NotFound(f"Artifact {artifact_id} not found")
    return artifact


def open_download(session: Session, artifact_id: uuid.UUID) -> tuple[Artifact, storage.ObjectStream]:
    """The artifact's metadata and an open stream of its bytes from MinIO."""
    artifact = get_artifact(session, artifact_id)
    try:
        return artifact, storage.open_object_stream(artifact.object_key)
    except storage.ObjectNotFound:
        raise NotFound(
            f"Artifact {artifact_id} is registered but its object {artifact.object_key} "
            f"is missing from storage"
        ) from None
    except (ClientError, BotoCoreError) as exc:
        raise Unavailable(f"Object storage is unavailable: {exc}") from exc
