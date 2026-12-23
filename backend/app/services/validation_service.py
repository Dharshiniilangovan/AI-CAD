"""Validating a stored design version: run the gates, store the results, log every rule."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.audit import events as ev
from app.graph.builder import GraphBuildError, comparable_graph
from app.models.design import DesignVersion
from app.models.enums import EventStatus
from app.models.validation import ValidationResult, ValidationRun
from app.rules import current_rules
from app.services import audit_service, design_service, graph_service, run_service
from app.services.audit_service import Actor
from app.services.errors import Invalid, NotFound
from app.validation.gaps import KNOWN_GAPS
from app.validation.runner import run_gates
from app.validation.types import (
    REGRESSION,
    Baseline,
    OverallStatus,
    RegressionOverride,
    RuleStatus,
    ValidationInput,
)

ACCEPTED = (OverallStatus.passed.value, OverallStatus.passed_with_flags.value)


def validate_version(
    session: Session,
    design_id: uuid.UUID,
    version: int,
    actor: Actor,
    *,
    halt_on_fail: bool = False,
    regression_override: RegressionOverride | None = None,
    run_id: uuid.UUID | None = None,
) -> ValidationRun:
    """Run the gates and store a new validation run with its results and audit events, all in the
    caller's transaction. Everything is evaluated before the first write, so each row is inserted
    once, complete, and the audit lock is held only while writing."""
    row = design_service.get_version(session, design_id, version)
    if run_id is not None:
        run_service.get_run(session, run_id)
    override = _checked_override(regression_override)
    loaded = current_rules()

    baseline_row = _find_baseline(session, design_id, version)
    graph, baseline, baseline_error = _graphs(session, row, baseline_row)
    outcome = run_gates(
        ValidationInput(
            spec=row.spec,
            metrics=row.metrics,
            features=row.features,
            mates=row.mates,
            roundtrip=row.roundtrip,
            rules=loaded.rules,
            graph=graph,
            baseline=baseline,
            baseline_error=baseline_error,
            regression_override=override,
        ),
        halt_on_fail=halt_on_fail,
    )

    validation_run_id = uuid.uuid4()
    override_json = (
        None
        if override is None
        else {"reason": override.reason, "approved_by": override.approved_by}
    )
    common: dict[str, Any] = {
        "run_id": run_id,
        "subject_type": "validation_run",
        "subject_id": str(validation_run_id),
    }
    started = audit_service.record(
        session,
        ev.VALIDATION_RUN_STARTED,
        actor,
        parent_event_id=run_service.root_event_id(session, run_id) if run_id else None,
        inputs={
            "design_id": str(design_id),
            "version": version,
            "rules_sha256": loaded.sha256,
            "regression_override": override_json,
            "halt_on_fail": halt_on_fail,
        },
        **common,
    )
    compared = baseline_row is not None and REGRESSION not in outcome.gates_not_run
    run = ValidationRun(
        id=validation_run_id,
        design_version_id=row.id,
        design_id=design_id,
        version=version,
        overall_status=outcome.overall_status.value,
        halt_on_fail=halt_on_fail,
        halted_after_gate=outcome.halted_after_gate,
        gates_not_run=outcome.gates_not_run,
        baseline_version=baseline_row.version if compared and baseline_row else None,
        regression_override=override_json,
        rules_snapshot=loaded.rules.model_dump(mode="json"),
        rules_sha256=loaded.sha256,
        run_id=run_id,
        started_event_id=started.id,
        created_by=actor.name,
    )
    session.add(run)
    session.flush()

    counts = {s.value: 0 for s in RuleStatus}
    for r in outcome.results:
        counts[r.status.value] += 1
        event = audit_service.record(
            session,
            ev.VALIDATION_RULE_EVALUATED,
            actor,
            parent_event_id=started.id,
            status=EventStatus.blocked if r.status is RuleStatus.failed else EventStatus.ok,
            inputs={"gate": r.gate, "rule": r.rule, "threshold": r.threshold},
            reasoning=r.message,
            output={
                "measured_value": r.measured_value,
                "unit": r.unit,
                "status": r.status.value,
            },
            **common,
        )
        run.results.append(
            ValidationResult(
                gate=r.gate,
                gate_order=r.gate_order,
                rule=r.rule,
                description=r.description,
                status=r.status.value,
                measured_value=r.measured_value,
                unit=r.unit,
                threshold=r.threshold,
                message=r.message,
                details=r.details,
                audit_event_id=event.id,
                created_at=event.ts,
            )
        )
    audit_service.record(
        session,
        ev.VALIDATION_RUN_COMPLETED,
        actor,
        parent_event_id=started.id,
        status=(
            EventStatus.blocked
            if outcome.overall_status is OverallStatus.failed
            else EventStatus.ok
        ),
        inputs={"design_id": str(design_id), "version": version},
        output={
            "overall_status": outcome.overall_status.value,
            "counts": counts,
            "halted_after_gate": outcome.halted_after_gate,
            "gates_not_run": outcome.gates_not_run,
            "baseline_version": run.baseline_version,
        },
        metadata={"known_gaps": list(KNOWN_GAPS)},
        **common,
    )
    session.flush()
    return run


def _checked_override(override: RegressionOverride | None) -> RegressionOverride | None:
    if override is None:
        return None
    reason, approved_by = override.reason.strip(), override.approved_by.strip()
    if not reason or not approved_by:
        raise Invalid("a regression override needs a non-empty reason and approved_by")
    return RegressionOverride(reason, approved_by)


def _find_baseline(session: Session, design_id: uuid.UUID, version: int) -> DesignVersion | None:
    """The latest earlier version whose MOST RECENT validation run accepted it."""
    latest_runs = (
        select(ValidationRun.version, ValidationRun.overall_status)
        .where(ValidationRun.design_id == design_id, ValidationRun.version < version)
        .distinct(ValidationRun.version)
        .order_by(
            ValidationRun.version.desc(), ValidationRun.created_at.desc(), ValidationRun.id.desc()
        )
    )
    for earlier, status in session.execute(latest_runs):
        if status in ACCEPTED:
            return design_service.get_version(session, design_id, earlier)
    return None


def _graphs(
    session: Session, row: DesignVersion, baseline_row: DesignVersion | None
) -> tuple[dict[str, Any] | None, Baseline | None, str | None]:
    """(graph of this version, baseline, why they cannot be compared), from Postgres only."""
    if baseline_row is None:
        return None, None, None
    try:
        base = comparable_graph(graph_service.payload_for(session, baseline_row))
        return comparable_graph(graph_service.payload_for(session, row)), Baseline(
            baseline_row.version, base
        ), None
    except GraphBuildError as exc:
        return None, None, str(exc)


# ------------------------------------------------------------------------ query


def list_runs(
    session: Session, design_id: uuid.UUID, version: int, limit: int = 50, offset: int = 0
) -> list[ValidationRun]:
    """Newest first, without loading the results."""
    row = design_service.get_version(session, design_id, version)
    q = (
        select(ValidationRun)
        .where(ValidationRun.design_version_id == row.id)
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(session.scalars(q))


def get_run(session: Session, validation_run_id: uuid.UUID) -> ValidationRun:
    run = session.scalar(
        select(ValidationRun)
        .where(ValidationRun.id == validation_run_id)
        .options(selectinload(ValidationRun.results))
    )
    if run is None:
        raise NotFound(f"Validation run {validation_run_id} not found")
    return run
