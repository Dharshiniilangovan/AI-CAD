"""The runtime orchestrator: one prompt, planned, executed agent by agent, built into a new design
version, validated and put in the knowledge graph, with every step in the audit trail.

Flow of one run (its id IS the audit run id, so GET /api/v1/runs/{id}/trace shows everything):

1. planning: planner_service.create_plan under the run. A plan that needs agents ends the run
   `blocked`; nothing is executed and no agent is created.
2. executing: the plan's parallel groups in order, the steps of a group one after the other. Each
   step is ONE worker-model call with the agent's own instructions, its reply held to a JSON schema
   built from the agent's manifest outputs. A tool agent (bound to a cad-mcp build tool) also writes
   `tool_arguments`: the complete spec sections its tool takes, typed from the tool's own schema.
   The orchestrator then calls that tool deterministically; the model never calls tools. Spec-only
   agents (factory agents, dfm and validation agents) only leave their output on the step.
3. The changed sections are merged into a copy of the spec, and `export_step_iges` builds it: cad-mcp
   stores STEP/IGES in MinIO and registers a NEW design version through the ingest endpoint (which
   also schedules the graph build). Nothing changed on an existing version: nothing is built.
4. validating: the six gates through validation_service, then the graph build with the results.

No database transaction is ever open during a model or tool call: every state change is committed
before one starts, because audit writers are serialised until commit.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.audit import events as ev
from app.audit.actor import Actor
from app.audit.context import AuditContext
from app.config import get_settings
from app.db import get_session_factory
from app.llm.client import LLMClient, get_llm_client
from app.llm.types import LLMError, LLMOutputError
from app.models.agent import AgentVersion
from app.models.audit import AuditEvent
from app.models.base import utcnow
from app.models.design import DesignVersion
from app.models.enums import ActorType, AgentStatus, ItemKind, ItemStatus, ModelTier, RunStatus
from app.models.orchestrator import TERMINAL_STATUSES, OrchestratorRun, OrchestratorStep
from app.models.plan import Plan
from app.models.validation import ValidationResult, ValidationRun
from app.rules import current_rules
from app.schemas.agents import IOField, Manifest
from app.services import (
    agent_service,
    audit_service,
    design_service,
    graph_service,
    markdown_service,
    planner_service,
    registry_service,
    run_service,
    validation_service,
)
from app.services.agent_factory_service import JSON_TYPES, check_output
from app.services.cad_tools import (
    CadToolError,
    CadTools,
    CadToolUnavailable,
    HttpCadTools,
    defaults_of,
    section_schemas,
)
from app.services.errors import Conflict, Invalid, NotFound, ServiceError

logger = logging.getLogger(__name__)

ORCHESTRATOR = Actor.agent("orchestrator")
RECOVERY = Actor.system("orchestrator-recovery")
CAD_SERVER = "cad_mcp"  # the platform's CAD MCP server in the registry
EXPORT_TOOL = "export_step_iges"  # the orchestrator's own export step; never an agent's tool
TOOL_ARGUMENTS = "tool_arguments"
FACTORY_ORIGIN = "agent-factory"  # provenance origin of agents the agent factory made: spec-only
DEFAULT_DESIGN_NAME = "toothbrush"
# Identifies this process. A run that is not finished and not owned by this boot was cut off by a
# restart (the work queue lives in memory).
BOOT_ID = uuid.uuid4().hex

COARSE: dict[str, RunStatus] = {
    "succeeded": RunStatus.succeeded,
    "succeeded_with_flags": RunStatus.succeeded,
    "failed_validation": RunStatus.failed,
    "failed": RunStatus.failed,
    "blocked": RunStatus.blocked,
}
DESIGN_RULE_PREFIXES_EXCLUDED = ("planner_", "agent_factory_")


def session_factory() -> sessionmaker[Session]:
    """Where background work opens its sessions (tests point this at their database)."""
    return get_session_factory()


def cad_tools_for(url: str) -> CadTools:
    return HttpCadTools(url)


# ===================================================================== creating runs


def _latest_version(session: Session, design_id: uuid.UUID) -> int:
    latest = session.scalar(select(func.max(DesignVersion.version)).where(DesignVersion.design_id == design_id))
    if latest is None:
        raise NotFound(f"Design {design_id} not found")
    return latest


def create_run(
    session: Session,
    actor: Actor,
    *,
    prompt: str,
    design_id: uuid.UUID | None = None,
    design_version: int | None = None,
    idempotency_key: str | None = None,
) -> tuple[OrchestratorRun, bool]:
    """Record a new run as `pending` and COMMIT it, so the worker finds it. Returns (run, created):
    a repeated idempotency key gives the run it created the first time."""
    if design_version is not None and design_id is None:
        raise Invalid("'design_version' needs a 'design_id'")
    if idempotency_key is not None:
        existing = session.scalar(select(OrchestratorRun).where(OrchestratorRun.idempotency_key == idempotency_key))
        if existing is not None:
            return _same_request(existing, prompt, design_id, design_version), False
    version = None
    if design_id is not None:
        version = design_version or _latest_version(session, design_id)
        design_service.get_version(session, design_id, version)  # 404 for an unknown version

    run = run_service.create_run(session, prompt, actor=actor)
    orch = OrchestratorRun(
        run_id=run.id,
        prompt=prompt,
        idempotency_key=idempotency_key,
        base_design_id=design_id,
        base_version=version,
        status="pending",
        created_by=actor.name,
        created_by_type=actor.type.value,
    )
    session.add(orch)
    try:
        session.flush()
    except IntegrityError:  # the same key, posted twice at once
        session.rollback()
        existing = session.scalar(select(OrchestratorRun).where(OrchestratorRun.idempotency_key == idempotency_key))
        if existing is None:
            raise
        return _same_request(existing, prompt, design_id, design_version), False
    session.commit()
    return orch, True


def _same_request(
    existing: OrchestratorRun, prompt: str, design_id: uuid.UUID | None, design_version: int | None
) -> OrchestratorRun:
    if (
        existing.prompt != prompt
        or existing.base_design_id != design_id
        or (design_version is not None and existing.base_version != design_version)
    ):
        raise Conflict(
            f"Idempotency key {existing.idempotency_key!r} was used for a different request (run {existing.run_id})"
        )
    return existing


def get_run(session: Session, run_id: uuid.UUID) -> OrchestratorRun:
    orch = session.get(OrchestratorRun, run_id)
    if orch is None:
        raise NotFound(f"Orchestrator run {run_id} not found")
    return orch


def list_runs(session: Session, status: str | None = None, limit: int = 50) -> list[OrchestratorRun]:
    q = select(OrchestratorRun).order_by(OrchestratorRun.created_at.desc(), OrchestratorRun.run_id)
    if status is not None:
        q = q.where(OrchestratorRun.status == status)
    return list(session.scalars(q.limit(limit)))


def steps_of(session: Session, run_id: uuid.UUID) -> list[OrchestratorStep]:
    return list(
        session.scalars(
            select(OrchestratorStep)
            .where(OrchestratorStep.run_id == run_id)
            .order_by(OrchestratorStep.group_index, OrchestratorStep.position)
        )
    )


# ======================================================================== the worker

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def submit(run_id: uuid.UUID) -> None:
    """Queue a run. One worker thread: Ollama serialises model calls anyway, and parallel runs
    would only make each other time out. Queued runs stay `pending`."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="orchestrator")
        _executor.submit(_execute_logged, run_id)


def shutdown() -> None:
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown(wait=False, cancel_futures=True)
            _executor = None


def _execute_logged(run_id: uuid.UUID) -> None:
    try:
        execute(run_id)
    except Exception:  # execute() records its own failures; this is the last line of defence
        logger.exception("orchestrator run %s crashed", run_id)


def execute(
    run_id: uuid.UUID,
    *,
    factory: sessionmaker[Session] | None = None,
    llm: LLMClient | None = None,
    tools: CadTools | None = None,
) -> OrchestratorRun | None:
    """Run one pending run to its end. Returns None if the run was not pending (already taken)."""
    factory = factory or session_factory()
    with factory() as session:
        orch = session.get(OrchestratorRun, run_id, with_for_update=True)
        if orch is None or orch.status != "pending":
            session.rollback()
            return None
        orch.worker_boot_id = BOOT_ID
        orch.started_at = utcnow()
        session.commit()
        flow = _Flow(session, orch, llm or get_llm_client(), tools)
        try:
            flow.run()
        except _Stop:
            pass
        except Exception as exc:  # anything unexpected still ends the run, with the reason
            logger.exception("orchestrator run %s failed unexpectedly", run_id)
            flow.fail(f"internal error: {type(exc).__name__}: {exc}")
        return orch


class _Stop(Exception):
    """The run reached an end state (already recorded and committed)."""


# ===================================================================== spec helpers


def spec_diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Field-level changes between two specs: [{path, from, to}], in section/field order."""
    changes: list[dict[str, Any]] = []
    for section in sorted(set(before) | set(after)):
        a, b = before.get(section) or {}, after.get(section) or {}
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key) or (key in a) != (key in b):
                changes.append({"path": f"{section}.{key}", "from": a.get(key), "to": b.get(key)})
    return changes


def default_spec(tools: list[dict[str, Any]]) -> dict[str, Any]:
    """cad-mcp's own defaults, read from the export tool's schema (DesignSpec)."""
    export = _tool(tools, EXPORT_TOOL)
    spec = section_schemas(export).get("spec")
    if spec is None:
        raise ServiceError(f"cad-mcp's {EXPORT_TOOL} has no 'spec' argument")
    return {name: defaults_of(section) for name, section in spec["properties"].items()}


def _tool(tools: list[dict[str, Any]], name: str) -> dict[str, Any]:
    for t in tools:
        if t.get("name") == name:
            return t
    raise CadToolUnavailable(f"cad-mcp does not offer the tool '{name}'")


def _section_reply_schema(section: dict[str, Any]) -> dict[str, Any]:
    props = {
        k: {"type": v.get("type", "number")} | ({"description": v["description"]} if v.get("description") else {})
        for k, v in section["properties"].items()
    }
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def step_model(outputs: Sequence[IOField], sections: dict[str, dict[str, Any]] | None) -> type[BaseModel]:
    """The reply format of a step: `tool_arguments` (tool agents only), then every manifest output
    that is not a cad_ref. Values are kept exactly as sent, so the checks see the raw reply."""
    fields: dict[str, Any] = {}
    required: list[str] = []
    if sections:
        fields["f_tool"] = (
            Any,
            Field(
                default=None,
                alias=TOOL_ARGUMENTS,
                json_schema_extra={
                    "type": "object",
                    "properties": {n: _section_reply_schema(s) for n, s in sections.items()},
                    "required": list(sections),
                    "additionalProperties": False,
                },
            ),
        )
        required.append(TOOL_ARGUMENTS)
    for i, o in enumerate(outputs):
        fields[f"f{i}"] = (
            Any,
            Field(
                default=None,
                alias=o.name,
                description=o.description or None,
                json_schema_extra={"type": JSON_TYPES.get(o.type, "string")},
            ),
        )
        required.append(o.name)
    config = ConfigDict(
        extra="allow", populate_by_name=True, protected_namespaces=(), json_schema_extra={"required": required}
    )
    return create_model("StepOutput", __config__=config, **fields)


def _same(a: Any, b: Any) -> bool:
    """Equal values, with true/false never equal to 1/0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return bool(a == b)


def check_consistency(
    outputs: Sequence[IOField], data: dict[str, Any], sections: dict[str, dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """Reported values against the values sent to the tool. Only `tool_arguments` reach the geometry,
    so a reported value that differs from the sent one would be a silent lie.

    For each reported output object, the ONE tool section that shares the most field names with it
    (names read from the live tool schema and the reply; no per-agent map) is compared on those
    shared fields only, so computed values (cavity_diameter_mm, ...) are never compared. A tie or no
    overlap skips the comparison. Returns (mismatches for the model, skip notes for the step)."""
    sent = data.get(TOOL_ARGUMENTS)
    problems: list[str] = []
    skipped: list[str] = []
    for o in outputs:
        reported = data.get(o.name)
        if not isinstance(reported, dict):
            continue
        overlap = {name: sorted(set(reported) & set(sec.get("properties") or {})) for name, sec in sections.items()}
        best = max((len(v) for v in overlap.values()), default=0)
        if best == 0:
            skipped.append(f"consistency check skipped: '{o.name}' shares no field with any section of the tool")
            continue
        top = sorted(name for name, v in overlap.items() if len(v) == best)
        if len(top) > 1:
            skipped.append(
                f"consistency check skipped: '{o.name}' shares {best} field(s) with each of the sections "
                f"{', '.join(top)}; no single section matches"
            )
            continue
        section = top[0]
        given = sent.get(section) if isinstance(sent, dict) else None
        if not isinstance(given, dict):
            continue  # check_tool_arguments reports the missing section
        for field_name in overlap[section]:
            if field_name in given and not _same(reported[field_name], given[field_name]):
                problems.append(
                    f"'{o.name}.{field_name}' reports {reported[field_name]!r} but "
                    f"'{TOOL_ARGUMENTS}.{section}.{field_name}' sends {given[field_name]!r}: they must agree, "
                    f"and only {TOOL_ARGUMENTS} change the design"
                )
    return problems, skipped


def check_tool_arguments(sections: dict[str, dict[str, Any]], value: Any) -> list[str]:
    if not isinstance(value, dict):
        return [f"'{TOOL_ARGUMENTS}' must be an object with the sections {sorted(sections)}"]
    problems = [f"'{TOOL_ARGUMENTS}.{s}' is not a section of this tool" for s in value if s not in sections]
    for name, section in sections.items():
        given = value.get(name)
        if not isinstance(given, dict):
            problems.append(f"'{TOOL_ARGUMENTS}.{name}' is missing; give every field of it")
            continue
        props = section["properties"]
        problems += [f"'{TOOL_ARGUMENTS}.{name}.{k}' is not a field of {name}" for k in given if k not in props]
        for key, prop in props.items():
            path = f"{TOOL_ARGUMENTS}.{name}.{key}"
            if key not in given:
                problems.append(f"'{path}' is missing; copy the current value if it does not change")
                continue
            v, kind = given[key], prop.get("type", "number")
            if kind == "boolean":
                if not isinstance(v, bool):
                    problems.append(f"'{path}' must be true or false, got {v!r}")
            elif isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                problems.append(f"'{path}' must be a number in mm or degrees, got {v!r}")
    return problems


def design_rules() -> dict[str, Any]:
    rules = current_rules().rules.model_dump(mode="json")
    return {k: v for k, v in rules.items() if not k.startswith(DESIGN_RULE_PREFIXES_EXCLUDED)}


def _compact(value: Any, limit: int = 2500) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[:limit] + " …(truncated)"


def step_messages(
    instructions: str,
    *,
    prompt: str,
    step: OrchestratorStep,
    reason: str,
    spec: dict[str, Any],
    rules: dict[str, Any],
    tool: str | None,
    sections: dict[str, dict[str, Any]] | None,
    outputs: Sequence[IOField],
    measurements: dict[str, Any],
    upstream: dict[str, Any],
) -> list[dict[str, str]]:
    parts = [
        f"Request: {prompt}",
        f"Your step ({step.step_id}): {step.purpose}",
        f"Why you were chosen: {reason}",
        "Current design parameters (mm and degrees):\n" + json.dumps(spec, indent=1, sort_keys=True),
        "Design rule limits in force now (config/rules.yaml; they take precedence over any limit "
        "written in your instructions):\n" + json.dumps(rules, sort_keys=True),
    ]
    if measurements:
        parts.append("Measured by earlier steps' CAD tools:\n" + _compact(measurements))
    if upstream:
        parts.append("Outputs of the steps you depend on:\n" + _compact(upstream))
    keys: list[str] = []
    if sections and tool:
        keys.append(
            f"- {TOOL_ARGUMENTS} (object): the complete {', '.join(sections)} sections for the tool "
            f"`{tool}`, every field with its final value. Apply the requested values exactly as asked, "
            "even outside the rule limits (the validation gates judge them). Copy every value the "
            "request does not ask to change unchanged from the current design parameters."
        )
    keys += [f"- {o.name} ({o.type}): {o.description}" for o in outputs]
    parts.append("Reply with one JSON object that has exactly these keys, every value filled in:\n" + "\n".join(keys))
    return [{"role": "system", "content": instructions}, {"role": "user", "content": "\n\n".join(parts)}]


# ======================================================================== the flow


class _Flow:
    def __init__(self, session: Session, orch: OrchestratorRun, llm: LLMClient, tools: CadTools | None) -> None:
        self.s = session
        self.orch = orch
        self.llm = llm
        self._tools = tools
        self._tool_list: list[dict[str, Any]] | None = None
        self.run_id = orch.run_id
        self.root = run_service.root_event_id(session, orch.run_id)
        self.requester = Actor(ActorType(orch.created_by_type), orch.created_by)
        self.settings = get_settings()

    # ---------------------------------------------------------------- bookkeeping

    def event(self, event_type: str, actor: Actor = ORCHESTRATOR, *, parent: uuid.UUID | None = None, **fields: Any) -> uuid.UUID:
        return audit_service.record(
            self.s,
            event_type,
            actor,
            run_id=self.run_id,
            parent_event_id=parent or self.root,
            subject_type=fields.pop("subject_type", "run"),
            subject_id=fields.pop("subject_id", str(self.run_id)),
            **fields,
        ).id

    def set(self, **changes: Any) -> None:
        for key, value in changes.items():
            setattr(self.orch, key, value)
        self.orch.updated_at = utcnow()

    def finish(self, status: str, *, error: str | None = None, outcome: dict[str, Any] | None = None, event_status: str = "ok") -> None:
        """Record the end state, close the audit run, commit, stop."""
        self.set(status=status, error=error, current_step_id=None, finished_at=utcnow())
        if outcome is not None:
            self.orch.outcome = {**(self.orch.outcome or {}), **outcome}
        flagged = [{"step_id": st.step_id, "agent": st.agent_name, **w} for st in steps_of(self.s, self.run_id)
                   for w in (st.warnings or []) if w.get("code") == "no_effective_change"]  # fmt: skip
        if flagged:
            self.orch.outcome = {**(self.orch.outcome or {}), "warnings": flagged}
        summary = self.summary()
        self.event(ev.RUN_COMPLETED, status=event_status, output=summary)
        run = run_service.get_run(self.s, self.run_id)
        if run.status not in run_service.TERMINAL:
            run_service.finish_run(self.s, self.run_id, COARSE[status], summary, actor=ORCHESTRATOR)
        self.s.commit()
        raise _Stop

    def summary(self) -> dict[str, Any]:
        o = self.orch
        return {
            "status": o.status,
            "plan_id": str(o.plan_id) if o.plan_id else None,
            "design_id": str(o.design_id) if o.design_id else None,
            "design_version": o.design_version,
            "validation_run_id": str(o.validation_run_id) if o.validation_run_id else None,
            "spec_changes": o.spec_changes,
            "error": o.error,
        }

    def fail(self, error: str) -> None:
        """End the run `failed`, from any state, keeping everything committed so far."""
        self.s.rollback()
        self.s.refresh(self.orch)
        if self.orch.status in TERMINAL_STATUSES:
            return
        for step in steps_of(self.s, self.run_id):
            if step.status == "running":
                step.status, step.error, step.finished_at = "failed", error, utcnow()
            elif step.status == "pending":
                step.status = "skipped"
        try:
            self.finish("failed", error=error, event_status="error")
        except _Stop:
            pass

    @property
    def tools(self) -> CadTools:
        if self._tools is None:
            self._tools = cad_tools_for(self._server_url())
        return self._tools

    def _server_url(self) -> str:
        item = registry_service.find_item(self.s, ItemKind.mcp_server, CAD_SERVER)
        versions = [] if item is None else registry_service.list_versions(self.s, item)
        published = [v for v in versions if v.status == ItemStatus.published]
        if not published:
            raise CadToolUnavailable(f"no published '{CAD_SERVER}' MCP server in the registry")
        return str(published[-1].spec["url"])

    def tool_list(self) -> list[dict[str, Any]]:
        if self._tool_list is None:
            self.s.commit()  # never wait on cad-mcp inside a transaction
            self._tool_list = self.tools.list_tools()
        return self._tool_list

    def call_tool(self, name: str, arguments: dict[str, Any], *, parent: uuid.UUID | None) -> tuple[dict[str, Any], int]:
        """One deterministic tool call, committed state before, `mcp.tool.call` after."""
        self.s.commit()
        started = time.perf_counter()
        error: Exception | None = None
        result: dict[str, Any] = {}
        try:
            result = self.tools.call(name, arguments, timeout=self.settings.orchestrator_tool_timeout_seconds)
        except (CadToolError, CadToolUnavailable) as exc:
            error = exc
        latency = round((time.perf_counter() - started) * 1000)
        self.event(
            ev.MCP_TOOL_CALL,
            parent=parent,
            subject_type="tool",
            subject_id=f"{CAD_SERVER}.{name}",
            status="error" if error else "ok",
            inputs={"server": CAD_SERVER, "tool": name, "arguments": arguments},
            output={"error": str(error), "error_type": type(error).__name__} if error else _tool_summary(result),
            metadata={"latency_ms": latency},
        )
        self.s.commit()
        if error is not None:
            raise error
        return result, latency

    # ---------------------------------------------------------------------- run

    def run(self) -> None:
        if self.orch.plan_id is None:
            plan = self.plan()
        else:  # a resumed run keeps the plan of the run it resumes
            plan = self.s.get(Plan, self.orch.plan_id)
            assert plan is not None
        if plan.status != "ready":
            self.block(plan)
        if run_service.get_run(self.s, self.run_id).status == RunStatus.pending:
            run_service.set_status(self.s, self.run_id, RunStatus.running)
        self.set(status="executing")
        self.s.commit()
        try:
            spec = self.execute_steps(plan)
            self.build_and_validate(spec)
        except (CadToolUnavailable, ServiceError) as exc:
            self.fail(str(exc))

    def plan(self) -> Plan:
        self.set(status="planning")
        self.event(ev.RUN_PLANNING, inputs={"prompt": self.orch.prompt, "design_id": _str(self.orch.base_design_id), "version": self.orch.base_version})
        self.s.commit()
        try:
            plan = planner_service.create_plan(
                self.s,
                self.orch.prompt,
                self.requester,
                design_id=self.orch.base_design_id,
                version=self.orch.base_version,
                llm=self.llm,
                run_id=self.run_id,
            )
        except ServiceError as exc:  # the planner has already recorded the failure and closed the run
            self.fail(f"planning failed: {exc}")
            raise _Stop from exc
        self.set(plan_id=plan.id)
        self.s.commit()
        return plan

    def block(self, plan: Plan) -> None:
        gaps = [g for g in plan.plan.get("gaps", []) if g.get("verdict") == "confirmed"]
        hint = [
            {
                "gap_id": g["gap_id"],
                "capability": g["capability"],
                "request": {"method": "POST", "path": "/api/v1/agent-factory/requests",
                            "body": {"plan_id": str(plan.id), "gap_id": g["gap_id"]}},
            }
            for g in gaps
        ]  # fmt: skip
        outcome = {"gaps": plan.plan.get("gaps", []), "hint": hint}
        error = (
            f"The plan needs {len(gaps)} capability(ies) no published agent has: "
            + "; ".join(g["capability"] for g in gaps)
            + ". Nothing was executed. Ask the agent factory for each gap (see outcome.hint)."
        )
        self.event(ev.RUN_BLOCKED, status="blocked", output=outcome, subject_type="plan", subject_id=str(plan.id))
        self.finish("blocked", error=error, outcome=outcome, event_status="blocked")

    # ------------------------------------------------------------------- steps

    def _ensure_steps(self, plan: Plan) -> list[OrchestratorStep]:
        existing = {s.step_id: s for s in steps_of(self.s, self.run_id)}
        by_id = {s["step_id"]: s for s in plan.plan["steps"]}
        for g, group in enumerate(plan.plan["parallel_groups"]):
            for p, step_id in enumerate(group):
                if step_id in existing:
                    continue
                s = by_id[step_id]
                row = OrchestratorStep(
                    run_id=self.run_id, step_id=step_id, group_index=g, position=p,
                    depends_on=list(s.get("depends_on", [])), purpose=s["purpose"],
                    agent_name=s["agent_name"], agent_version=s["agent_version"], status="pending",
                )  # fmt: skip
                self.s.add(row)
        self.s.flush()
        return steps_of(self.s, self.run_id)

    def execute_steps(self, plan: Plan) -> dict[str, Any]:
        steps = self._ensure_steps(plan)
        reasons = {s["step_id"]: s.get("reason", "") for s in plan.plan["steps"]}
        if self.orch.base_spec is None:
            if self.orch.base_design_id is not None:
                base = design_service.get_version(self.s, self.orch.base_design_id, self.orch.base_version)
                self.set(base_spec=copy.deepcopy(base.spec))
            else:
                self.set(base_spec=default_spec(self.tool_list()))
        self.s.commit()
        spec = copy.deepcopy(self.orch.base_spec)
        measurements: dict[str, Any] = {}
        for step in steps:
            if step.status == "succeeded":  # reused from the run this one resumes
                if step.kind == "tool" and step.output:
                    spec = _merge(spec, step.output.get(TOOL_ARGUMENTS) or {})
                if step.tool_result:
                    measurements[step.step_id] = _measured(step.tool_result)
                continue
            spec = self.run_step(step, reasons.get(step.step_id, ""), spec, measurements, steps)
        return spec

    def _agent_version(self, step: OrchestratorStep) -> AgentVersion:
        agent = agent_service.find_agent(self.s, step.agent_name)
        if agent is None:
            raise _StepError(f"agent '{step.agent_name}' does not exist")
        ver = agent_service.get_version(self.s, agent, step.agent_version)
        if ver.status != AgentStatus.published:
            raise _StepError(
                f"agent '{step.agent_name}' v{step.agent_version} is {ver.status.value}, not published; "
                "only published versions run"
            )
        return ver

    def _classify(self, name: str, ver: AgentVersion, manifest: Manifest) -> str | None:
        """The cad-mcp build tool this agent drives, or None for a spec-only agent. Agents made by the
        agent factory deliver parameter specifications only, whatever tools their manifest names."""
        if ver.provenance.get("origin") == FACTORY_ORIGIN:
            return None
        declared: set[str] = set()
        for b in ver.bindings:
            if b.get("kind") == ItemKind.mcp_server.value and b.get("name") == CAD_SERVER:
                item = registry_service.find_published_version(self.s, ItemKind.mcp_server, CAD_SERVER, b["version"])
                if item is not None:
                    declared |= set(item.spec.get("declared_tools", []))
        geometry = [t for t in manifest.tools if t in declared and t != EXPORT_TOOL]
        if len(geometry) > 1:
            raise _StepError(f"agent '{name}' v{ver.version} names several build tools {geometry}; one per step is supported")
        return geometry[0] if geometry else None

    def run_step(
        self,
        step: OrchestratorStep,
        reason: str,
        spec: dict[str, Any],
        measurements: dict[str, Any],
        steps: list[OrchestratorStep],
    ) -> dict[str, Any]:
        step.status, step.started_at, step.error = "running", utcnow(), None
        self.set(current_step_id=step.step_id)
        started_id: uuid.UUID | None = None
        try:
            ver = self._agent_version(step)
            manifest = Manifest.model_validate(ver.manifest)
            tool = self._classify(step.agent_name, ver, manifest)
            step.kind, step.tool_name = ("tool" if tool else "spec_only"), tool
            started_id = self.event(
                ev.RUN_STEP_STARTED,
                subject_type="step",
                subject_id=step.step_id,
                inputs={"step_id": step.step_id, "agent": step.agent_name, "version": step.agent_version,
                        "kind": step.kind, "tool": tool, "group": step.group_index, "depends_on": step.depends_on},
            )  # fmt: skip
            self.s.commit()
            return self._run_step(step, ver, manifest, tool, reason, spec, measurements, steps, started_id)
        except (_StepError, CadToolError, CadToolUnavailable, ServiceError) as exc:
            self.step_failed(step, str(exc), started_id)
            raise AssertionError("unreachable") from exc  # step_failed ends the run

    def _run_step(
        self,
        step: OrchestratorStep,
        ver: AgentVersion,
        manifest: Manifest,
        tool: str | None,
        reason: str,
        spec: dict[str, Any],
        measurements: dict[str, Any],
        steps: list[OrchestratorStep],
        started_id: uuid.UUID,
    ) -> dict[str, Any]:
        sections = section_schemas(_tool(self.tool_list(), tool)) if tool else None
        outputs = [o for o in manifest.outputs if o.type != "cad_ref"]
        doc = markdown_service.get_doc(self.s, ver.prompt_doc_id)
        instructions = markdown_service.get_version(self.s, doc, ver.prompt_version).content
        done = {s.step_id: s for s in steps if s.status == "succeeded"}
        upstream = {d: done[d].output for d in step.depends_on if d in done and done[d].output}
        messages = step_messages(
            instructions, prompt=self.orch.prompt, step=step, reason=reason, spec=spec, rules=design_rules(),
            tool=tool, sections=sections, outputs=outputs, measurements=measurements, upstream=upstream,
        )  # fmt: skip
        step.request = {"tool": tool, "sections": list(sections or {}), "spec_before": spec,
                        "user_message": messages[1]["content"], "prompt_doc_version": ver.prompt_version}  # fmt: skip
        self.s.commit()

        def validate(parsed: BaseModel, is_last: bool) -> list[str]:
            data = parsed.model_dump(by_alias=True)
            problems = [c["detail"] for c in check_output(outputs, data) if not c["ok"]]
            if sections is not None:
                problems += check_tool_arguments(sections, data.get(TOOL_ARGUMENTS))
                problems += check_consistency(outputs, data, sections)[0]
            return problems

        started = time.perf_counter()
        try:
            result = self.llm.chat_structured(
                messages,
                ModelTier.worker,
                step_model(outputs, sections),
                think=False,
                audit=AuditContext(self.s, self.run_id, started_id, Actor.agent(step.agent_name, step.agent_version)),
                num_ctx=self.settings.orchestrator_step_num_ctx,
                validate=validate,
                timeout=self.settings.orchestrator_step_timeout_seconds,
            )
        except LLMOutputError as exc:
            step.llm_latency_ms = round((time.perf_counter() - started) * 1000)
            raise _StepError(f"the agent gave no valid output after {1 + self.settings.llm_max_retries} attempts: {exc}") from exc
        except LLMError as exc:
            step.llm_latency_ms = round((time.perf_counter() - started) * 1000)
            raise _StepError(f"the worker model is unavailable: {exc}") from exc
        step.llm_latency_ms = round((time.perf_counter() - started) * 1000)
        step.llm_attempts = result.attempts
        data = result.parsed.model_dump(by_alias=True)
        output = {k: data[k] for k in ([TOOL_ARGUMENTS] if sections else []) + [o.name for o in outputs]}
        step.output = output
        warnings: list[dict[str, str]] = []
        if sections:
            warnings += [{"code": "consistency_check_skipped", "message": m}
                         for m in check_consistency(outputs, data, sections)[1]]  # fmt: skip
        step.warnings = warnings
        self.s.commit()  # the llm.call event, and the output, before the tool call

        new_spec = spec
        if tool and sections:
            arguments = {name: output[TOOL_ARGUMENTS][name] for name in sections}
            new_spec = _merge(spec, arguments)
            step.spec_changes = spec_diff(spec, new_spec)
            if self.orch.base_design_id is not None and not step.spec_changes:
                # Not an error (asking for the current value is legitimate), but worth seeing: a model
                # that reports a change and does not send it ends here.
                step.warnings = [*warnings, {"code": "no_effective_change", "message": (
                    "no_effective_change: the tool step changed no parameter; its tool_arguments repeat "
                    "the values the step started from")}]  # fmt: skip
            try:
                tool_result, latency = self.call_tool(tool, arguments, parent=started_id)
            except CadToolError as exc:
                raise _StepError(f"{tool} refused the parameters: {exc}") from exc
            except CadToolUnavailable as exc:
                raise _StepError(f"{tool} could not be called: {exc}") from exc
            step.tool_latency_ms = latency
            step.tool_result = _tool_summary(tool_result)
            measurements[step.step_id] = _measured(tool_result)
            # A new dict, never an in-place change: the committed value is this same object, so an
            # in-place change would compare equal to it and never be written.
            output = {**output, **{o.name: {"tool": tool, "part": tool_result.get("part"), "see": "tool_result"}
                                   for o in manifest.outputs if o.type == "cad_ref"}}
            step.output = output
        else:
            step.spec_changes = []
        step.status, step.finished_at = "succeeded", utcnow()
        self.event(
            ev.RUN_STEP_COMPLETED,
            parent=started_id,
            subject_type="step",
            subject_id=step.step_id,
            output={"step_id": step.step_id, "kind": step.kind, "spec_changes": step.spec_changes,
                    "output_keys": sorted(output), "warnings": step.warnings},
            metadata={"llm_latency_ms": step.llm_latency_ms, "llm_attempts": step.llm_attempts,
                      "tool_latency_ms": step.tool_latency_ms},
        )  # fmt: skip
        self.s.commit()
        return new_spec

    def step_failed(self, step: OrchestratorStep, error: str, started_id: uuid.UUID | None) -> None:
        # Keep what the step got so far (and the llm.call event the client recorded); roll back only
        # a transaction that a database error has already broken.
        if not self.s.is_active:
            self.s.rollback()
            self.s.refresh(step)
        step.status, step.error, step.finished_at = "failed", error, utcnow()
        self.event(ev.RUN_STEP_FAILED, parent=started_id, status="error", subject_type="step",
                   subject_id=step.step_id, output={"step_id": step.step_id, "error": error})  # fmt: skip
        for other in steps_of(self.s, self.run_id):
            if other.status == "pending":
                other.status = "skipped"
                self.event(ev.RUN_STEP_SKIPPED, status="blocked", subject_type="step", subject_id=other.step_id,
                           output={"step_id": other.step_id, "reason": f"step {step.step_id} failed"})  # fmt: skip
        self.finish("failed", error=f"step {step.step_id} ({step.agent_name}) failed: {error}", event_status="error")

    # ------------------------------------------------------- build and validate

    def build_and_validate(self, spec: dict[str, Any]) -> None:
        assert self.orch.base_spec is not None
        changes = spec_diff(self.orch.base_spec, spec)
        self.set(result_spec=spec, spec_changes=changes)
        steps = steps_of(self.s, self.run_id)
        geometry_ran = any(s.kind == "tool" for s in steps)
        if self.orch.design_version is None:
            if (self.orch.base_design_id is not None and not changes) or (self.orch.base_design_id is None and not geometry_ran):
                self.finish("succeeded", outcome={"geometry": "unchanged", "note": "no parameter changed, so no new version was built"})
            self.export(spec)
        if self.orch.validation_run_id is None:
            self.validate()
        self.complete()

    def export(self, spec: dict[str, Any]) -> None:
        existing = self._exported_version()
        if existing is None:
            arguments: dict[str, Any] = {"spec": spec, "design_name": self._design_name(), "run_id": str(self.run_id)}
            if self.orch.base_design_id is not None:
                arguments |= {"design_id": str(self.orch.base_design_id), "parent_version": self.orch.base_version}
            try:
                result, _ = self.call_tool(EXPORT_TOOL, arguments, parent=None)
            except CadToolError as exc:
                self.fail(f"{EXPORT_TOOL} refused the merged spec: {exc}")
                raise _Stop from exc
            except CadToolUnavailable as exc:
                self.fail(f"{EXPORT_TOOL} could not be called: {exc}")
                raise _Stop from exc
            design_id, version = uuid.UUID(result["design_id"]), int(result["version"])
        else:
            design_id, version = existing.design_id, existing.version
        row = design_service.get_version(self.s, design_id, version)
        self.set(design_id=design_id, design_version=version)
        self.event(
            ev.RUN_VERSION_CREATED,
            subject_type="design_version",
            subject_id=f"{design_id}/{version}",
            output={"design_id": str(design_id), "version": version, "parent_version": row.parent_version,
                    "artifacts": [{"id": str(a.id), "kind": a.kind.value, "object_key": a.object_key} for a in row.artifacts],
                    "spec_changes": self.orch.spec_changes, "reused": existing is not None},
        )  # fmt: skip
        self.s.commit()

    def _exported_version(self) -> DesignVersion | None:
        """A version an earlier attempt of this run (or the run it resumes) already registered."""
        run_ids = [self.run_id] + ([self.orch.resumed_from_run_id] if self.orch.resumed_from_run_id else [])
        return self.s.scalar(
            select(DesignVersion).where(DesignVersion.run_id.in_(run_ids)).order_by(DesignVersion.created_at.desc()).limit(1)
        )

    def _design_name(self) -> str:
        if self.orch.base_design_id is not None:
            return str(design_service.get_design(self.s, self.orch.base_design_id)["name"])
        return DEFAULT_DESIGN_NAME

    def validate(self) -> None:
        assert self.orch.design_id is not None and self.orch.design_version is not None
        self.set(status="validating")
        self.s.commit()
        vrun = validation_service.validate_version(
            self.s, self.orch.design_id, self.orch.design_version, ORCHESTRATOR, run_id=self.run_id
        )
        self.set(validation_run_id=vrun.id)
        self.s.commit()
        # As the validation endpoint does: the graph gets the version with its results.
        graph_service.build_in_background(self.orch.design_id, self.orch.design_version)
        graph = self._graph_outcome()
        self.event(ev.RUN_GRAPH_UPDATED, status="ok" if graph["status"] == "built" else "error",
                   subject_type="design_version", subject_id=f"{self.orch.design_id}/{self.orch.design_version}",
                   output=graph)  # fmt: skip
        self.orch.outcome = {**(self.orch.outcome or {}), "graph": graph}
        self.s.commit()

    def _graph_outcome(self) -> dict[str, Any]:
        events = list(
            self.s.scalars(
                select(AuditEvent)
                .where(AuditEvent.run_id == self.run_id, AuditEvent.event_type.in_([ev.GRAPH_DESIGN_BUILT, ev.GRAPH_BUILD_FAILED]))
                .order_by(AuditEvent.seq.desc())
                .limit(1)
            )
        )
        if not events:
            return {"status": "unknown", "note": "no graph event was recorded; POST /api/v1/graph/rebuild rebuilds it"}
        e = events[0]
        if e.event_type == ev.GRAPH_BUILD_FAILED:
            return {"status": "failed", "event_id": str(e.id), "detail": e.output,
                    "note": "the run result stands; POST /api/v1/graph/rebuild rebuilds it"}  # fmt: skip
        return {"status": "built", "event_id": str(e.id)}

    def complete(self) -> None:
        vrun = self.s.get(ValidationRun, self.orch.validation_run_id)
        assert vrun is not None
        results = list(self.s.scalars(select(ValidationResult).where(ValidationResult.validation_run_id == vrun.id)))
        failed = [_rule(r) for r in results if r.status == "fail"]
        flagged = [_rule(r) for r in results if r.status == "flag"]
        validation = {"validation_run_id": str(vrun.id), "overall_status": vrun.overall_status,
                      "rule_count": len(results), "failed": failed, "flagged": flagged}  # fmt: skip
        self.event(ev.RUN_VALIDATION_COMPLETED, status="error" if failed else ("flagged" if flagged else "ok"),
                   subject_type="validation_run", subject_id=str(vrun.id), output=validation)  # fmt: skip
        if vrun.overall_status == "failed":
            self.finish("failed_validation", error="; ".join(r["message"] for r in failed),
                        outcome={"validation": validation}, event_status="error")  # fmt: skip
        status = "succeeded_with_flags" if vrun.overall_status == "passed_with_flags" else "succeeded"
        self.finish(status, outcome={"validation": validation}, event_status="flagged" if flagged else "ok")


class _StepError(Exception):
    pass


def _str(value: Any) -> str | None:
    return None if value is None else str(value)


def _merge(spec: dict[str, Any], sections: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(spec)
    for name, values in sections.items():
        out[name] = {**(out.get(name) or {}), **values}
    return out


def _tool_summary(result: dict[str, Any]) -> dict[str, Any]:
    """The tool result without the bulky parts (features, artifacts' internals stay in the version)."""
    return {k: v for k, v in result.items() if k not in ("features", "mates")}


def _measured(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k not in ("features", "mates", "assumed_defaults", "artifacts")}


def _rule(r: ValidationResult) -> dict[str, Any]:
    return {"rule": r.rule, "gate": r.gate, "status": r.status, "measured_value": r.measured_value,
            "unit": r.unit, "threshold": r.threshold, "message": r.message}  # fmt: skip


# ============================================================== restart and resume


def recover_interrupted(factory: sessionmaker[Session] | None = None) -> list[uuid.UUID]:
    """At startup: every unfinished run that this process does not own was cut off by a restart (its
    queue lived in memory). Mark it `failed`, saying where it stopped, so nothing stays `executing`
    forever. Its stored results stay; POST .../resume continues it as a new linked run."""
    factory = factory or session_factory()
    recovered: list[uuid.UUID] = []
    with factory() as session:
        ids = list(
            session.scalars(
                select(OrchestratorRun.run_id).where(
                    OrchestratorRun.status.not_in(TERMINAL_STATUSES),
                    (OrchestratorRun.worker_boot_id.is_(None)) | (OrchestratorRun.worker_boot_id != BOOT_ID),
                )
            )
        )
        for run_id in ids:
            orch = session.get(OrchestratorRun, run_id, with_for_update=True)
            if orch is None or orch.status in TERMINAL_STATUSES:
                session.rollback()
                continue
            where = orch.status + (f" (step {orch.current_step_id})" if orch.current_step_id else "")
            error = f"interrupted by a backend restart during {where}"
            for step in steps_of(session, run_id):
                if step.status == "running":
                    step.status, step.error, step.finished_at = "failed", "interrupted by a backend restart", utcnow()
                elif step.status == "pending":
                    step.status = "skipped"
            audit_service.record(
                session, ev.RUN_INTERRUPTED, RECOVERY, run_id=run_id,
                parent_event_id=run_service.root_event_id(session, run_id),
                subject_type="run", subject_id=str(run_id), status="error",
                inputs={"status": orch.status, "step": orch.current_step_id, "boot_id": orch.worker_boot_id},
                output={"error": error, "resume": f"POST /api/v1/orchestrator/runs/{run_id}/resume"},
            )  # fmt: skip
            orch.status, orch.error, orch.finished_at, orch.updated_at = "failed", error, utcnow(), utcnow()
            run = run_service.get_run(session, run_id)
            if run.status not in run_service.TERMINAL:
                run_service.finish_run(session, run_id, RunStatus.failed, {"error": error}, actor=RECOVERY)
            session.commit()
            recovered.append(run_id)
    return recovered


def resume(session: Session, actor: Actor, run_id: uuid.UUID) -> tuple[OrchestratorRun, bool]:
    """Continue a failed run as a NEW run linked to it: succeeded steps are reused (not re-run), a
    version it already exported (and its validation) is reused. Asking again returns the same
    resumed run. COMMITS."""
    old = get_run(session, run_id)
    existing = session.scalar(select(OrchestratorRun).where(OrchestratorRun.resumed_from_run_id == run_id))
    if existing is not None:
        return existing, False
    if old.status != "failed":
        raise Conflict(f"Run {run_id} is {old.status}; only a failed run can be resumed")
    run = run_service.create_run(session, old.prompt, actor=actor)
    exported = session.scalar(
        select(DesignVersion).where(DesignVersion.run_id == run_id).order_by(DesignVersion.created_at.desc()).limit(1)
    )
    design = (old.design_id, old.design_version) if old.design_version is not None else (
        (exported.design_id, exported.version) if exported is not None else (None, None)
    )
    validation_run_id = old.validation_run_id if old.design_version is not None else None
    orch = OrchestratorRun(
        run_id=run.id, prompt=old.prompt, base_design_id=old.base_design_id, base_version=old.base_version,
        plan_id=old.plan_id, status="pending", base_spec=old.base_spec, design_id=design[0],
        design_version=design[1], validation_run_id=validation_run_id, resumed_from_run_id=old.run_id,
        created_by=actor.name, created_by_type=actor.type.value,
    )  # fmt: skip
    session.add(orch)
    try:
        session.flush()
    except IntegrityError:  # resumed twice at once
        session.rollback()
        again = session.scalar(select(OrchestratorRun).where(OrchestratorRun.resumed_from_run_id == run_id))
        if again is None:
            raise
        return again, False
    reused: list[str] = []
    for step in steps_of(session, run_id):
        copy_ = OrchestratorStep(
            run_id=run.id, step_id=step.step_id, group_index=step.group_index, position=step.position,
            depends_on=step.depends_on, purpose=step.purpose, agent_name=step.agent_name,
            agent_version=step.agent_version, status="pending",
        )  # fmt: skip
        if step.status == "succeeded":
            for attr in ("kind", "tool_name", "request", "output", "spec_changes", "tool_result", "warnings",
                         "llm_attempts", "llm_latency_ms", "tool_latency_ms", "started_at", "finished_at"):  # fmt: skip
                setattr(copy_, attr, getattr(step, attr))
            copy_.status = "succeeded"
            copy_.reused_from_step_id = step.reused_from_step_id or step.id
            reused.append(step.step_id)
        session.add(copy_)
    session.flush()
    for target in (run.id, old.run_id):
        audit_service.record(
            session, ev.RUN_RESUMED, actor, run_id=target,
            parent_event_id=run_service.root_event_id(session, target),
            subject_type="run", subject_id=str(target),
            inputs={"resumed_from_run_id": str(old.run_id), "resumed_as_run_id": str(run.id)},
            output={"reused_steps": reused, "reused_version": design[1], "plan_id": _str(old.plan_id)},
        )  # fmt: skip
    session.commit()
    return orch, True


# ========================================================================= reading


def describe(session: Session, orch: OrchestratorRun) -> dict[str, Any]:
    """Everything GET /orchestrator/runs/{id} shows."""
    plan = session.get(Plan, orch.plan_id) if orch.plan_id else None
    artifacts: list[dict[str, Any]] = []
    if orch.design_id is not None and orch.design_version is not None:
        row = design_service.get_version(session, orch.design_id, orch.design_version)
        artifacts = [
            {"id": a.id, "kind": a.kind.value, "filename": a.filename, "object_key": a.object_key,
             "size_bytes": a.size_bytes, "sha256": a.sha256}
            for a in row.artifacts
        ]  # fmt: skip
    resumed_as = session.scalar(select(OrchestratorRun.run_id).where(OrchestratorRun.resumed_from_run_id == orch.run_id))
    return {
        "run_id": orch.run_id,
        "status": orch.status,
        "run_status": run_service.get_run(session, orch.run_id).status.value,
        "prompt": orch.prompt,
        "idempotency_key": orch.idempotency_key,
        "base_design_id": orch.base_design_id,
        "base_version": orch.base_version,
        "plan": None
        if plan is None
        else {
            "plan_id": plan.id,
            "status": plan.status,
            "steps": plan.plan.get("steps", []),
            "parallel_groups": plan.plan.get("parallel_groups", []),
            "skipped_agents": plan.plan.get("skipped_agents", []),
            "gaps": plan.plan.get("gaps", []),
            "latency_ms": plan.latency_ms,
            "attempts": plan.attempts,
        },
        "steps": steps_of(session, orch.run_id),
        "spec_changes": orch.spec_changes,
        "design_id": orch.design_id,
        "design_version": orch.design_version,
        "artifacts": artifacts,
        "validation_run_id": orch.validation_run_id,
        "outcome": orch.outcome,
        "error": orch.error,
        "current_step_id": orch.current_step_id,
        "resumed_from_run_id": orch.resumed_from_run_id,
        "resumed_as_run_id": resumed_as,
        "created_by": orch.created_by,
        "created_at": orch.created_at,
        "started_at": orch.started_at,
        "finished_at": orch.finished_at,
        "trace": f"/api/v1/runs/{orch.run_id}/trace",
    }
