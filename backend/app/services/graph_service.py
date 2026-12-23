"""Building and reading the design knowledge graph.

Postgres is the source of truth; the graph is derived from it and can always be rebuilt."""
from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from neo4j.exceptions import AuthError, DriverError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.audit import events as ev
from app.audit.actor import Actor
from app.db import get_session_factory
from app.graph import builder, reader
from app.graph import get_driver
from app.graph.diff import DESIGN_METRIC_KEYS, diff_design_graphs
from app.models.design import Design, DesignVersion
from app.models.base import utcnow
from app.models.enums import EventStatus
from app.models.validation import ValidationResult, ValidationRun
from app.services import audit_service, design_service
from app.services.errors import Invalid, NotFound, Unavailable

logger = logging.getLogger(__name__)

GRAPH_BUILDER = Actor.system("graph-builder")
VALIDATION_STATUSES = ("pass", "fail", "flag")


@contextmanager
def neo4j_errors() -> Iterator[None]:
    """Neo4j being down is a 503 with a readable message, not a stack trace."""
    try:
        yield
    except (DriverError, AuthError, OSError) as exc:
        raise Unavailable(f"Neo4j is unreachable: {type(exc).__name__}: {exc}") from exc
    except ValueError as exc:
        # The driver reports a host name that does not resolve (Neo4j's container is stopped) as
        # a bare ValueError. Any other ValueError is a bug of ours and must stay visible.
        if str(exc).startswith("Cannot resolve address"):
            raise Unavailable(f"Neo4j is unreachable: {type(exc).__name__}: {exc}") from exc
        raise


def _not_in_graph(design_id: uuid.UUID, version: int | None = None) -> NotFound:
    what = f"Design {design_id}" if version is None else f"Design {design_id} version {version}"
    return NotFound(
        f"{what} is not in the graph (unknown, or not built yet: POST /api/v1/graph/reconcile "
        f"builds missing versions)"
    )


# ------------------------------------------------------------------------ build


def _source(
    session: Session, design_id: uuid.UUID, row: DesignVersion
) -> tuple[builder.DesignSource, uuid.UUID | None]:
    design = session.get(Design, design_id)
    assert design is not None
    events = audit_service.list_events(
        session,
        event_type=ev.DESIGN_VERSION_CREATED,
        subject_type="design_version",
        subject_id=str(row.id),
        limit=1,
    )
    run = None
    if events:
        e = events[0]
        run = builder.AgentRunSource(
            event_id=str(e.id),
            actor_type=e.actor_type.value,
            actor_name=e.actor_name,
            run_id=None if e.run_id is None else str(e.run_id),
            ts=e.ts.isoformat(),
            event_type=e.event_type,
        )
    else:
        logger.warning(
            "design %s version %s has no %s audit event: building without an AgentRun",
            design_id,
            row.version,
            ev.DESIGN_VERSION_CREATED,
        )
    return builder.DesignSource(
        design_id=str(design_id),
        version=row.version,
        name=design.name,
        parent_version=row.parent_version,
        spec_sha256=row.spec_sha256,
        created_by=row.created_by,
        created_at=row.created_at.isoformat(),
        spec=row.spec,
        key_metrics=design_service.metrics_summary(row.metrics),
        features=list(row.features),
        mates=list(row.mates),
        artifacts=[
            builder.ArtifactSource(
                artifact_id=str(a.id),
                kind=a.kind.value,
                filename=a.filename,
                sha256=a.sha256,
                size_bytes=a.size_bytes,
                object_key=a.object_key,
            )
            for a in row.artifacts
        ],
        agent_run=run,
        validation_results=_validation_results(session, row),
    ), (events[0].id if events else None)


def _validation_results(session: Session, row: DesignVersion) -> list[builder.ValidationSource]:
    """Every rule result of every validation run of this version, oldest run first."""
    q = (
        select(ValidationResult)
        .join(ValidationRun, ValidationRun.id == ValidationResult.validation_run_id)
        .where(ValidationRun.design_version_id == row.id)
        .order_by(ValidationRun.created_at, ValidationRun.id, ValidationResult.gate_order)
    )
    return [
        builder.ValidationSource(
            validation_run_id=str(r.validation_run_id),
            gate=r.gate,
            rule=r.rule,
            status=r.status,
            measured_value=r.measured_value,
            threshold=r.threshold,
            message=r.message,
            audit_event_id=str(r.audit_event_id),
            created_at=r.created_at.isoformat(),
        )
        for r in session.scalars(q)
    ]


def payload_for(session: Session, row: DesignVersion) -> builder.GraphPayload:
    """The version's graph payload, built in memory from Postgres. Raises GraphBuildError."""
    source, _ = _source(session, row.design_id, row)
    return builder.build_payload(source)


def _serialize_builds(session: Session, design_id: uuid.UUID, version: int) -> None:
    """One build of a version at a time, until this transaction ends. Taken BEFORE the source is
    read, so a build that read older validation results cannot overwrite a newer one."""
    key = f"graph-build:{builder.design_key(str(design_id), version)}"
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


def build_design_graph(
    session: Session,
    driver: Any,
    design_id: uuid.UUID,
    version: int,
    *,
    audit_session_factory: sessionmaker[Session] | None = None,
) -> dict[str, Any]:
    """(Re)build one version's subgraph from Postgres in a single Neo4j transaction.

    Records `graph.design.built` or `graph.build.failed` in the audit trail. Raises NotFound for
    an unknown version, Invalid if the stored data cannot be mapped, Unavailable if Neo4j is down."""
    row = design_service.get_version(session, design_id, version)
    _serialize_builds(session, design_id, version)
    source, version_event_id = _source(session, design_id, row)
    subject = {"subject_type": "design_version", "subject_id": str(row.id)}
    try:
        payload = builder.build_payload(source)
        with neo4j_errors():
            counts = builder.write_design_graph(driver, payload)
    except Exception as exc:
        _record(
            audit_session_factory,
            ev.GRAPH_BUILD_FAILED,
            row,
            version_event_id,
            status=EventStatus.error,
            output={"error": str(exc), "error_type": type(exc).__name__},
            **subject,
        )
        if isinstance(exc, builder.GraphBuildError):
            raise Invalid(str(exc)) from exc
        raise
    _record(
        audit_session_factory,
        ev.GRAPH_DESIGN_BUILT,
        row,
        version_event_id,
        output=counts,
        **subject,
    )
    return {"design_id": design_id, "version": version, **counts}


def _record(
    factory: sessionmaker[Session] | None,
    event_type: str,
    row: DesignVersion,
    parent_event_id: uuid.UUID | None,
    *,
    subject_type: str,
    subject_id: str,
    output: Any,
    status: EventStatus = EventStatus.ok,
) -> None:
    """Write an audit event in its own transaction; never let that hide the real outcome."""
    try:
        audit_service.record_committed(
            event_type,
            GRAPH_BUILDER,
            run_id=row.run_id,
            parent_event_id=parent_event_id,
            subject_type=subject_type,
            subject_id=subject_id,
            status=status,
            inputs={"design_id": str(row.design_id), "version": row.version},
            output=output,
            session_factory=factory,
        )
    except Exception:
        logger.exception("could not record %s for design %s v%s", event_type, row.design_id, row.version)


def build_in_background(design_id: uuid.UUID, version: int) -> None:
    """The after-ingest build. Own DB session, shared Neo4j driver; never raises, so it can
    never affect the ingest that scheduled it. Failures are in the log and the audit trail."""
    try:
        factory = get_session_factory()
        with factory() as session:
            build_design_graph(
                session, get_driver(), design_id, version, audit_session_factory=factory
            )
    except Exception as exc:
        logger.warning(
            "background graph build of design %s v%s failed: %s: %s",
            design_id,
            version,
            type(exc).__name__,
            exc,
        )


def reconcile(
    session: Session,
    driver: Any,
    *,
    audit_session_factory: sessionmaker[Session] | None = None,
) -> dict[str, Any]:
    """Build every (design, version) in Postgres that has no Design node yet, oldest first."""
    with neo4j_errors():
        present = reader.read_design_keys(driver)
    rows = session.execute(
        select(DesignVersion.design_id, DesignVersion.version)
        .join(Design, Design.id == DesignVersion.design_id)
        .order_by(Design.created_at, Design.id, DesignVersion.version)
    ).all()
    built: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    skipped = 0
    aborted = False
    for design_id, version in rows:
        if builder.design_key(str(design_id), version) in present:
            skipped += 1
            continue
        if aborted:
            failed.append({"design_id": design_id, "version": version, "error": "skipped: Neo4j went away"})
            continue
        try:
            build_design_graph(
                session, driver, design_id, version, audit_session_factory=audit_session_factory
            )
            built.append({"design_id": design_id, "version": version})
        except Unavailable as exc:
            aborted = True  # no point trying the rest against a dead database
            failed.append({"design_id": design_id, "version": version, "error": str(exc)})
        except Exception as exc:
            failed.append({"design_id": design_id, "version": version, "error": str(exc)})
    return {"built": built, "skipped": skipped, "failed": failed}


# ------------------------------------------------------------------------ reads


def stats(driver: Any) -> dict[str, dict[str, int]]:
    with neo4j_errors():
        return reader.read_stats(driver)


def subgraph(driver: Any, design_id: uuid.UUID, version: int) -> dict[str, Any]:
    with neo4j_errors():
        found = reader.read_subgraph(driver, str(design_id), version)
    if found is None:
        raise _not_in_graph(design_id, version)
    return found


def features(driver: Any, design_id: uuid.UUID, version: int, ftype: str | None) -> list[dict[str, Any]]:
    with neo4j_errors():
        found = reader.read_features(driver, str(design_id), version, ftype)
    if found is None:
        raise _not_in_graph(design_id, version)
    return found


def lineage(driver: Any, design_id: uuid.UUID, version: int | None) -> dict[str, Any]:
    with neo4j_errors():
        found = reader.read_lineage(driver, str(design_id), version)
    if found is None:
        raise _not_in_graph(design_id, version)
    return {
        "design_id": design_id,
        "from_version": found[0]["version"],
        "lineage": [
            {
                "version": p["version"],
                "key": p["key"],
                "parent_version": p.get("parent_version"),
                "name": p.get("name"),
                "created_by": p.get("created_by"),
                "created_at": p.get("created_at"),
                "metrics": {k: p[k] for k in DESIGN_METRIC_KEYS if k in p},
            }
            for p in found
        ],
    }


def diff(driver: Any, design_id: uuid.UUID, from_version: int, to_version: int) -> dict[str, Any]:
    with neo4j_errors():
        graphs = [reader.read_design_graph(driver, str(design_id), v) for v in (from_version, to_version)]
    for g, v in zip(graphs, (from_version, to_version)):
        if g is None:
            raise _not_in_graph(design_id, v)
    assert graphs[0] is not None and graphs[1] is not None
    return {
        "design_id": design_id,
        "from_version": from_version,
        "to_version": to_version,
        **diff_design_graphs(graphs[0], graphs[1]),
    }


def provenance(driver: Any, design_id: uuid.UUID, version: int, feature_name: str) -> dict[str, Any]:
    with neo4j_errors():
        found = reader.read_provenance(driver, str(design_id), version, feature_name)
    if not found["feature"]:
        raise NotFound(
            f"Feature {feature_name!r} of design {design_id} version {version} is not in the graph"
        )
    run = found["run"]
    if run is None:
        raise NotFound(
            f"Feature {feature_name!r} of design {design_id} version {version} has no recorded "
            f"provenance (no design.version.created audit event)"
        )
    return {
        "feature": feature_name,
        "design_id": design_id,
        "version": version,
        "produced_by": {
            "audit_event_id": run["event_id"],
            "actor_type": run["actor_type"],
            "actor_name": run["actor_name"],
            "run_id": run.get("run_id"),
            "ts": run["ts"],
        },
        "audit_event_url": f"/api/v1/audit/events/{run['event_id']}",
    }


# ------------------------------------------------------------ validation results


def add_validation_result(
    driver: Any,
    design_id: uuid.UUID | str,
    version: int,
    gate: str,
    rule: str,
    status: str,
    measured_value: float | None,
    threshold: Any,
    message: str,
    audit_event_id: uuid.UUID | str | None = None,
    *,
    validation_run_id: uuid.UUID | str,
) -> str:
    """Attach one stored rule result to a design version's node; returns its key.

    Postgres (validation_results) is the source of truth: this only mirrors a row that exists
    there, with the same key and properties as the builder. The next rebuild removes a node that
    has no row. Normal validation does not need this: it rebuilds the version."""
    if status not in VALIDATION_STATUSES:
        raise Invalid(f"status must be one of {', '.join(VALIDATION_STATUSES)} (got {status!r})")
    did = str(design_id)
    props = builder.validation_props(
        did,
        version,
        builder.ValidationSource(
            validation_run_id=str(validation_run_id),
            gate=gate,
            rule=rule,
            status=status,
            measured_value=measured_value,
            threshold=threshold,
            message=message,
            audit_event_id=None if audit_event_id is None else str(audit_event_id),
            created_at=utcnow().isoformat(),
        ),
    )

    def write(tx: Any) -> bool:
        rec = tx.run(
            "MATCH (d:Design {key: $dkey}) MERGE (v:ValidationResult {key: $key}) SET v = $props "
            "MERGE (d)-[:VALIDATED_BY]->(v) RETURN v.key AS key",
            dkey=builder.design_key(did, version),
            key=props["key"],
            props=props,
        ).single()
        return rec is not None

    with neo4j_errors():
        builder.ensure_schema_once(driver)
        with driver.session() as session:
            created = session.execute_write(write)
    if not created:
        raise _not_in_graph(uuid.UUID(did), version)
    return props["key"]
