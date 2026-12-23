"""The planner: which registered agents does a design request need, in what order, and what is
missing?

The choice is the model's, made from the capability manifests it is shown. This module retrieves the
candidates, checks the answer against the registry and stores it. It never picks an agent itself:
if the model gives no valid plan, planning fails."""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import events as ev
from app.audit.actor import Actor
from app.audit.context import AuditContext
from app.config import get_settings
from app.llm import LLMClient, LLMError, LLMOutputError, get_llm_client
from app.models.agent import Agent, AgentVersion
from app.models.base import utcnow
from app.models.enums import AgentStatus, EventStatus, ModelTier, RunStatus
from app.models.plan import Plan
from app.rules import current_rules
from app.schemas.agents import IOField, Manifest
from app.schemas.plans import (
    ClosestAgent,
    DesignContext,
    GapDraft,
    PlanDocument,
    PlanDraft,
    PlanGap,
    PlanRequest,
    PlanStep,
    Requirement,
)
from app.services import (
    agent_service,
    audit_service,
    design_service,
    embedding_service,
    graph_service,
    markdown_service,
    run_service,
)
from app.services.errors import BadGateway, Conflict, Invalid, NotFound, ServiceError, Unavailable

PROMPT_DOC = "planner_system_prompt"
PLANNER = Actor.agent("planner")


@dataclass(frozen=True)
class Candidate:
    name: str
    version: int
    similarity: float
    manifest: dict[str, Any]


# ------------------------------------------------------------ what the model is given


def _prompt_doc(session: Session) -> tuple[str, int]:
    """Content and number of the planner prompt's active version."""
    doc = markdown_service.get_doc_by_name(session, PROMPT_DOC)
    if doc is None or doc.active_version is None:
        raise Unavailable(
            f"The planner has no prompt: Markdown doc '{PROMPT_DOC}' is missing. "
            f"Run `python -m app.seed` to create it"
        )
    return markdown_service.get_version(session, doc, doc.active_version).content, doc.active_version


def _feature_line(feature: dict[str, Any]) -> str:
    name, ftype = feature.get("name"), feature.get("type")
    label = f"{name}" if name == ftype else f"{name} ({ftype})"
    parameters = feature.get("parameters")
    if not isinstance(parameters, dict) or not parameters:
        return label
    return f"{label}: " + ", ".join(f"{k}={v}" for k, v in sorted(parameters.items()))


def load_design(
    session: Session, design_id: uuid.UUID, version: int | None, driver: Any = None
) -> DesignContext:
    """The features of a stored version (default: the latest), from the graph if it can answer,
    otherwise from Postgres."""
    design = design_service.get_design(session, design_id)
    if version is None:
        version = design["latest_version"]
        if version is None:
            raise NotFound(f"Design {design_id} has no versions")
    row = design_service.get_version(session, design_id, version)
    try:
        if driver is None:
            driver = graph_service.get_driver()
        features, source = graph_service.features(driver, design_id, version, None), "graph"
    except (Unavailable, NotFound):  # Neo4j is down, or this version is not built yet
        features, source = row.features, "postgres"
    return DesignContext(
        design_id=design_id,
        version=version,
        name=design["name"],
        source=source,
        summary=sorted(_feature_line(f) for f in features if isinstance(f, dict)),
    )


def shortlist(session: Session, prompt: str, k: int) -> list[Candidate]:
    """The k published agents (highest published version of each) closest to the request."""
    return [
        Candidate(agent.name, ver.version, round(score, 4), ver.manifest)
        for ver, agent, score in agent_service.search(session, prompt, k, latest_only=True)
    ]


def _not_searchable(session: Session) -> list[str]:
    """Published agents the shortlist cannot see: their highest published version has no embedding."""
    rows = session.execute(
        select(Agent.name, AgentVersion.manifest_embedding.is_(None))
        .join(AgentVersion, AgentVersion.agent_id == Agent.id)
        .where(AgentVersion.status == AgentStatus.published)
        .order_by(Agent.name, AgentVersion.version)
    )
    return [name for name, missing in {n: m for n, m in rows}.items() if missing]


def build_messages(
    system_prompt: str, prompt: str, candidates: Sequence[Candidate], design: DesignContext | None
) -> list[dict[str, Any]]:
    parts = [f"Request: {prompt}"]
    if design is not None:
        parts.append(
            f"This request changes an existing design, '{design.name}' version {design.version}. "
            "Its features (mm, degrees):\n" + "\n".join(f"- {line}" for line in design.summary)
        )
    shown = [
        {
            "name": c.name,
            "version": c.version,
            "similarity": round(c.similarity, 3),
            **{
                key: c.manifest.get(key)
                for key in ("summary", "inputs", "outputs", "tools", "skills", "tags")
            },
        }
        for c in candidates
    ]
    parts.append("Candidate agents:\n" + json.dumps(shown, indent=1, ensure_ascii=False))
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


# ------------------------------------------------------- checking what the model wrote


def check_draft(
    draft: PlanDraft,
    candidates: Sequence[Candidate],
    published: dict[str, int],
    known: set[str] | None = None,
) -> list[str]:
    """Every way the draft breaks the rules, worded for the model to act on.

    `published` is each agent's highest published version right now, `known` every agent name."""
    problems: list[str] = []
    shortlisted = {c.name: c for c in candidates}

    def unusable(name: str) -> str | None:
        if name in shortlisted:
            return None if name in published else f"agent '{name}' is no longer published"
        if name in published:
            return f"agent '{name}' is not one of the candidates"
        if known is not None and name in known:
            return f"agent '{name}' is not published and not one of the candidates"
        return f"agent '{name}' does not exist"

    earlier: list[str] = []
    used: list[str] = []
    for step in draft.steps:
        where = f"step '{step.step_id}'"
        if step.step_id in earlier:
            problems.append(f"{where}: the step_id is used twice")
        if reason := unusable(step.agent_name):
            problems.append(f"{where}: {reason}; use only the candidate agents")
        elif step.agent_version != published[step.agent_name]:
            problems.append(
                f"{where}: agent_version of '{step.agent_name}' must be "
                f"{published[step.agent_name]}, not {step.agent_version}"
            )
        if step.agent_name in used:
            problems.append(f"{where}: agent '{step.agent_name}' is already used; use each agent once")
        # Only earlier steps may be named, so the graph cannot have a cycle.
        for dep in dict.fromkeys(step.depends_on):
            if dep not in earlier:
                problems.append(f"{where}: depends_on '{dep}' is not an earlier step")
        earlier.append(step.step_id)
        used.append(step.agent_name)

    skipped = [s.agent_name for s in draft.skipped_agents]
    for name in sorted({n for n in skipped if skipped.count(n) > 1}):
        problems.append(f"skipped_agents lists '{name}' more than once")
    for name in sorted(set(skipped)):
        if name in used:
            problems.append(f"agent '{name}' is both a step and in skipped_agents; keep only one")
        elif name not in shortlisted:
            problems.append(f"skipped_agents: '{name}' is not one of the candidates")
    for name in shortlisted:
        if name not in used and name not in skipped:
            problems.append(
                f"candidate '{name}' is missing: make it a step, or add it to skipped_agents with a reason"
            )

    # The analysis and the decisions must tell the same story, or a need could vanish silently.
    if not draft.requirements:
        problems.append("requirements is empty: list the work the request asks for")
    covering = {r.covered_by for r in draft.requirements if r.covered_by is not None}
    for name in sorted(covering - set(used)):
        problems.append(f"requirements say '{name}' covers work, but it is not a step")
    if draft.requirements:
        for name in sorted(set(used) - covering):
            problems.append(
                f"agent '{name}' is a step, but no requirement is covered_by it; drop the step, or "
                f"name the requirement it covers"
            )
    if not draft.gaps:
        for r in draft.requirements:
            if r.covered_by is None:
                problems.append(f"requirement '{r.need}' is covered by no agent, but gaps is empty")
    if not draft.steps and not draft.gaps:
        problems.append("the plan has no steps and no gaps")
    return problems


def gap_text(gap: GapDraft) -> str:
    """The gap written the way manifests are embedded, so the two are comparable."""

    def fields(names: list[str]) -> list[IOField]:
        return [IOField(name=n, type="any") for n in names]

    return embedding_service.manifest_to_text(
        Manifest(
            summary=gap.capability,
            inputs=fields(gap.required_inputs),
            outputs=fields(gap.required_outputs),
            tools=gap.tools_needed,
        )
    )


def verify_gap(session: Session, gap: GapDraft, gap_id: str, threshold: float) -> PlanGap:
    """Compare a reported gap with every published agent, not only the shortlisted ones."""
    hits = agent_service.search(session, gap_text(gap), 1, latest_only=True)
    closest = None
    if hits:
        _, agent, score = hits[0]
        closest = ClosestAgent(agent_name=agent.name, similarity=round(score, 4))
    covered = closest is not None and closest.similarity >= threshold
    return PlanGap(
        **gap.model_dump(),
        gap_id=gap_id,
        closest_existing=closest,
        verdict="likely_covered" if covered else "confirmed",
    )


def parallel_groups(steps: Sequence[PlanStep]) -> list[list[str]]:
    """Steps that can run together, in execution order. Needs depends_on to name earlier steps only."""
    level: dict[str, int] = {}
    groups: list[list[str]] = []
    for step in steps:
        level[step.step_id] = 1 + max((level[d] for d in step.depends_on), default=-1)
        if level[step.step_id] == len(groups):
            groups.append([])
        groups[level[step.step_id]].append(step.step_id)
    return groups


def _registry_now(session: Session) -> tuple[dict[str, int], set[str]]:
    rows = agent_service.list_agents(session)
    return {a.name: pub for a, _, pub in rows if pub is not None}, {a.name for a, _, _ in rows}


class _Checker:
    """The client's `validate` hook. Keeps the verified gaps of the last draft it saw."""

    def __init__(self, session: Session, candidates: Sequence[Candidate], threshold: float) -> None:
        self.session, self.candidates, self.threshold = session, candidates, threshold
        self.gaps: list[PlanGap] = []

    def __call__(self, draft: PlanDraft, is_last: bool) -> list[str]:
        published, known = _registry_now(self.session)
        problems = check_draft(draft, self.candidates, published, known)
        self.gaps = [
            verify_gap(self.session, gap, f"g{i}", self.threshold)
            for i, gap in enumerate(draft.gaps, start=1)
        ]
        if draft.gaps and not draft.steps and all(g.verdict != "confirmed" for g in self.gaps):
            problems.append("the plan has no steps, and published agents look able to cover every gap")
        # A covered gap is worth another try, but not worth failing over: the last reply keeps it.
        if not is_last:
            used = {s.agent_name for s in draft.steps}
            for g in self.gaps:
                if g.verdict == "likely_covered" and g.closest_existing.agent_name not in used:
                    problems.append(
                        f"gap '{g.capability}' looks covered by the published agent "
                        f"'{g.closest_existing.agent_name}' (similarity "
                        f"{g.closest_existing.similarity:.2f}): read its manifest again, and if it "
                        f"covers the work make it a step and drop the gap"
                    )
        return problems


# ------------------------------------------------------------------------ the plan


def _reasoning(requirements: Sequence[Requirement]) -> str:
    """The model's own analysis, as text for the audit trail."""
    return "\n".join(
        f"{i}. {r.need} -> {r.covered_by or 'NO AGENT'}: {r.why}"
        for i, r in enumerate(requirements, start=1)
    )


def _document(
    draft: PlanDraft,
    gaps: list[PlanGap],
    request: PlanRequest,
    design: DesignContext | None,
    not_searchable: list[str],
) -> PlanDocument:
    steps = [
        s.model_copy(update={"depends_on": list(dict.fromkeys(s.depends_on))}) for s in draft.steps
    ]
    notes = [n.strip() for n in draft.notes if n.strip()]
    for g in gaps:
        if g.verdict == "likely_covered":
            notes.append(
                f"Warning: gap {g.gap_id} ('{g.capability}') is probably already covered by "
                f"'{g.closest_existing.agent_name}' (similarity {g.closest_existing.similarity:.2f})."
            )
    if not_searchable:
        notes.append(
            "Warning: these published agents have no embedding and were not considered: "
            + ", ".join(not_searchable)
            + "."
        )
    return PlanDocument(
        request=request,
        design_context=design,
        status="needs_agents" if any(g.verdict == "confirmed" for g in gaps) else "ready",
        requirements=draft.requirements,
        steps=steps,
        parallel_groups=parallel_groups(steps),
        skipped_agents=draft.skipped_agents,
        gaps=gaps,
        notes=notes,
    )


def create_plan(
    session: Session,
    prompt: str,
    actor: Actor,
    *,
    design_id: uuid.UUID | None = None,
    version: int | None = None,
    llm: LLMClient | None = None,
    run_id: uuid.UUID | None = None,
    driver: Any = None,
) -> Plan:
    """Plan one request and store the result.

    COMMITS `session` twice: the run and the events known so far before the model is called (audit
    writers are serialised until commit, and the call takes tens of seconds), then the plan with the
    rest of the events. A failure is committed too, before the error is raised. The run stays
    `pending` after a plan, for whoever executes it, and is `failed` if planning fails."""
    # The caller's mistakes first (422, 404): nothing is created for them.
    if version is not None and design_id is None:
        raise Invalid("'version' needs a 'design_id'")
    design = None if design_id is None else load_design(session, design_id, version, driver)
    if run_id is not None and (run := run_service.get_run(session, run_id)).status in run_service.TERMINAL:
        raise Conflict(f"Run {run_id} is already {run.status.value}; it cannot get a plan")
    settings = get_settings()
    threshold = current_rules().rules.planner_gap_similarity_threshold
    system_prompt, doc_version = _prompt_doc(session)
    request = PlanRequest(prompt=prompt, design_id=design_id, version=design.version if design else None)

    # Embedding the request can be slow, so it happens before the first event takes the audit lock.
    candidates: list[Candidate] = []
    search_error: Unavailable | None = None
    try:
        candidates = shortlist(session, prompt, settings.planner_candidates_k)
    except Unavailable as exc:
        search_error = exc
    not_searchable = _not_searchable(session)

    if run_id is None:
        run_id = run_service.create_run(session, prompt, actor=actor).id
    requested_id = audit_service.record(
        session,
        ev.PLAN_REQUESTED,
        actor,
        run_id=run_id,
        parent_event_id=run_service.root_event_id(session, run_id),
        subject_type="run",
        subject_id=str(run_id),
        inputs={
            **request.model_dump(mode="json"),
            "design_context": design.model_dump(mode="json") if design else None,
            "prompt_doc": PROMPT_DOC,
            "prompt_doc_version": doc_version,
        },
    ).id

    def event(
        event_type: str, *, subject: tuple[str, uuid.UUID] = ("run", run_id), **fields: Any
    ) -> None:
        audit_service.record(
            session,
            event_type,
            PLANNER,
            run_id=run_id,
            parent_event_id=requested_id,
            subject_type=subject[0],
            subject_id=str(subject[1]),
            **fields,
        )

    def fail(exc: Exception, error: ServiceError) -> NoReturn:
        event(
            ev.PLAN_FAILED,
            status=EventStatus.error,
            output={"error": str(exc), "error_type": type(exc).__name__},
        )
        run_service.finish_run(
            session, run_id, RunStatus.failed, {"error": str(error)}, actor=PLANNER
        )
        session.commit()  # the request's session rolls back on errors; keep the record
        raise error from exc

    if search_error is not None:
        fail(search_error, search_error)
    event(
        ev.PLAN_CANDIDATES,
        inputs={"query": prompt, "k": settings.planner_candidates_k},
        output={
            "candidates": [
                {"agent_name": c.name, "version": c.version, "similarity": c.similarity}
                for c in candidates
            ],
            "not_searchable": not_searchable,
        },
    )
    session.commit()

    checker = _Checker(session, candidates, threshold)
    started = time.perf_counter()
    try:
        result = (llm or get_llm_client()).chat_structured(
            build_messages(system_prompt, prompt, candidates, design),
            ModelTier.planner,
            PlanDraft,
            think=False,  # the `requirements` analysis is the reasoning trace
            audit=AuditContext(session, run_id, requested_id, PLANNER),
            num_ctx=settings.planner_num_ctx,
            validate=checker,
            timeout=settings.planner_timeout_seconds,
        )
    except LLMOutputError as exc:
        fail(exc, BadGateway(f"The planner model gave no valid plan: {exc}"))
    except LLMError as exc:
        fail(exc, Unavailable(f"The planner model is unavailable: {exc}"))
    except Unavailable as exc:  # the embedding service went away while checking a gap
        fail(exc, exc)
    latency_ms = round((time.perf_counter() - started) * 1000)

    document = _document(result.parsed, checker.gaps, request, design, not_searchable)
    plan = Plan(
        prompt=prompt,
        design_id=request.design_id,
        version=request.version,
        status=document.status,
        plan=document.model_dump(mode="json"),
        prompt_doc_version=doc_version,
        model=result.model,
        attempts=result.attempts,
        latency_ms=latency_ms,
        run_id=run_id,
        created_by=actor.name,
        created_at=utcnow(),
    )
    session.add(plan)
    session.flush()
    event(
        ev.PLAN_CREATED,
        subject=("plan", plan.id),
        reasoning=_reasoning(document.requirements),
        output={
            "plan_id": str(plan.id),
            "status": document.status,
            "steps": [s.agent_name for s in document.steps],
            "step_count": len(document.steps),
            "skipped_count": len(document.skipped_agents),
            "gaps": [
                {"capability": g.capability, "verdict": g.verdict}
                | ({"closest": g.closest_existing.model_dump()} if g.closest_existing else {})
                for g in document.gaps
            ],
            "confirmed_gap_count": sum(g.verdict == "confirmed" for g in document.gaps),
        },
        metadata={
            "model": result.model,
            "attempts": result.attempts,
            "latency_ms": latency_ms,
            "prompt_doc_version": doc_version,
            "gap_similarity_threshold": threshold,
        },
    )
    session.commit()
    return plan


# --------------------------------------------------------------------------- reads


def get_plan(session: Session, plan_id: uuid.UUID) -> Plan:
    plan = session.get(Plan, plan_id)
    if plan is None:
        raise NotFound(f"Plan {plan_id} not found")
    return plan


def list_plans(session: Session, *, limit: int = 50, design_id: uuid.UUID | None = None) -> list[Plan]:
    """Newest first."""
    q = select(Plan).order_by(Plan.created_at.desc(), Plan.id)
    if design_id is not None:
        q = q.where(Plan.design_id == design_id)
    return list(session.scalars(q.limit(limit)))
