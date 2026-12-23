"""The Agent Factory: close a confirmed capability gap with a new registered agent.

1. Duplicate check: the gap, written like a manifest, against every draft, testing and published agent
   version. Above `agent_factory_duplicate_similarity` it is a duplicate; from
   `agent_factory_judge_min_similarity` up to that an LLM judge decides; below it is new.
2. Draft: one planner-tier call writes the manifest, name, bindings (published registry items only),
   instructions and a validation case; deterministic checks send errors back to the model.
3. Auto-test: the worker model runs the new agent's own instructions on the validation case; every
   declared output must be present, of the declared type and not empty. The result is recorded through
   the registry's test-result mechanism.
4. Sign-off: published through the registry's normal gate after a human approves, or at once when the
   policy `agent_factory_require_signoff` is false.

Every status change is an audit event under one run. The session is committed before each model call
so the audit lock is never held while a model thinks."""
from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from pydantic import BaseModel, ConfigDict, Field, create_model
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import events as ev
from app.audit.actor import Actor
from app.audit.context import AuditContext
from app.config import get_settings
from app.llm import LLMClient, LLMError, LLMOutputError, LLMUnreachable, get_llm_client
from app.models.agent import Agent, AgentVersion
from app.models.agent_factory import AgentFactoryRequest
from app.models.base import utcnow
from app.models.enums import AgentStatus, EventStatus, ItemKind, ItemStatus, ModelTier, RunStatus
from app.models.markdown import MarkdownDoc
from app.models.registry import RegistryItem, RegistryItemVersion
from app.rules import Rules, current_rules
from app.schemas.agents import Binding, IOField, Manifest
from app.schemas.agent_factory import (
    FactoryDraft,
    GapSpec,
    JudgeVerdict,
)
from app.schemas.plans import GapDraft
from app.services import (
    agent_service,
    audit_service,
    embedding_service,
    markdown_service,
    planner_service,
    run_service,
)
from app.services.errors import BadGateway, Conflict, NotFound, ServiceError, Unavailable

FACTORY = Actor.agent("agent-factory")
FACTORY_PROMPT_DOC = "agent_factory_system_prompt"
JUDGE_PROMPT_DOC = "agent_factory_duplicate_judge_prompt"
SIGNOFF_POLICY_KEY = "agent_factory_require_signoff"

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,58}_agent$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# Words that make a name look like a new edition of something that exists.
EDITION_WORDS = frozenset(
    {"new", "improved", "updated", "better", "extended", "alt", "copy", "next", "enhanced", "advanced",
     "plus", "pro", "another", "second", "revised"}
)  # fmt: skip
EDITION_RE = re.compile(r"^(v\d+|\d+)$")
INSTRUCTIONS_MAX_CHARS = 6000
JSON_TYPES = {
    "number": "number", "integer": "integer", "string": "string",
    "boolean": "boolean", "object": "object", "list": "array",
}  # fmt: skip
TOP_SHOWN = 5
JUDGE_CANDIDATES = 3
TEST_NUM_CTX = 8192


# ------------------------------------------------------------------------ helpers


def _now() -> str:
    return utcnow().isoformat()


def _doc(session: Session, name: str) -> tuple[str, int]:
    """Content and number of a prompt document's active version."""
    doc = markdown_service.get_doc_by_name(session, name)
    if doc is None or doc.active_version is None:
        raise Unavailable(
            f"The agent factory has no prompt: Markdown doc '{name}' is missing. "
            f"Run `python -m app.seed` to create it"
        )
    return markdown_service.get_version(session, doc, doc.active_version).content, doc.active_version


def gap_text(gap: GapSpec) -> str:
    """The gap written the way manifests are embedded (capability, inputs, outputs, tools)."""
    return planner_service.gap_text(GapDraft(**gap.model_dump()))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _set(req: AgentFactoryRequest, **fields: Any) -> None:
    for key, value in fields.items():
        setattr(req, key, value)
    req.updated_at = utcnow()


# ------------------------------------------------------------- duplicate check


@dataclass(frozen=True)
class Candidate:
    agent_name: str
    version: int
    status: str
    similarity: float
    manifest: dict[str, Any]

    def brief(self) -> dict[str, Any]:
        return {
            "agent_name": self.agent_name,
            "version": self.version,
            "status": self.status,
            "similarity": round(self.similarity, 4),
        }


def score_agents(
    session: Session, vec: Sequence[float], *, exclude_agent: uuid.UUID | None = None
) -> tuple[list[Candidate], list[str]]:
    """Every agent's best non-deprecated version, most similar first, and the versions that could not
    be compared (no stored embedding and the embedding service did not answer)."""
    rows = session.execute(
        select(AgentVersion, Agent)
        .join(Agent, Agent.id == AgentVersion.agent_id)
        .where(AgentVersion.status != AgentStatus.deprecated)
    ).all()
    best: dict[str, Candidate] = {}
    not_compared: list[str] = []
    for ver, agent in rows:
        if agent.id == exclude_agent:
            continue
        emb = ver.manifest_embedding
        if emb is None:  # compare anyway; nothing is stored
            emb = embedding_service.embed_text(embedding_service.manifest_to_text(ver.manifest))
        if emb is None:
            not_compared.append(f"{agent.name} v{ver.version}")
            continue
        cand = Candidate(agent.name, ver.version, ver.status.value, _cosine(vec, list(emb)), ver.manifest)
        if agent.name not in best or cand.similarity > best[agent.name].similarity:
            best[agent.name] = cand
    ranked = sorted(best.values(), key=lambda c: (-c.similarity, c.agent_name))
    return ranked, not_compared


def judge_messages(
    system_prompt: str, gap: GapSpec, candidates: Sequence[Candidate]
) -> list[dict[str, Any]]:
    shown = [
        {
            **c.brief(),
            **{key: c.manifest.get(key) for key in ("summary", "inputs", "outputs", "tools")},
        }
        for c in candidates
    ]
    content = (
        "Requested capability:\n"
        + json.dumps(gap.model_dump(), indent=1, ensure_ascii=False)
        + "\n\nClosest existing agents:\n"
        + json.dumps(shown, indent=1, ensure_ascii=False)
    )
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": content}]


def check_verdict(verdict: JudgeVerdict, candidates: Sequence[Candidate]) -> list[str]:
    names = [c.agent_name for c in candidates]
    if verdict.duplicate and verdict.agent_name not in names:
        return [f"agent_name must be one of {names} when duplicate is true, not {verdict.agent_name!r}"]
    return []


# ---------------------------------------------------------------- registry view


@dataclass
class RegistryView:
    """What a draft may use and must not repeat, read from the registry."""

    published: dict[tuple[str, str, int], dict[str, Any]] = field(default_factory=dict)
    descriptions: dict[tuple[str, str], str] = field(default_factory=dict)
    agent_names: set[str] = field(default_factory=set)
    # Agents whose every version is deprecated (rejected or retired): their exact names stay taken,
    # but a new name may contain them.
    retired_agent_names: set[str] = field(default_factory=set)
    manifests: list[Manifest] = field(default_factory=list)

    def all_tools(self) -> set[str]:
        tools: set[str] = set()
        for (kind, name, _), spec in self.published.items():
            if kind == ItemKind.mcp_server.value:
                tools.update(spec.get("declared_tools") or [])
            elif kind == ItemKind.tool.value:
                tools.add(name)
        return tools

    def catalogue(self) -> list[dict[str, Any]]:
        """Each published item at its highest published version, as the model sees it."""
        latest: dict[tuple[str, str], int] = {}
        for kind, name, version in self.published:
            latest[(kind, name)] = max(version, latest.get((kind, name), 0))
        shown = []
        for (kind, name), version in sorted(latest.items()):
            spec = self.published[(kind, name, version)]
            entry: dict[str, Any] = {"kind": kind, "name": name, "version": version}
            if self.descriptions.get((kind, name)):
                entry["description"] = self.descriptions[(kind, name)]
            if kind == ItemKind.mcp_server.value:
                entry["declared_tools"] = spec.get("declared_tools") or []
            elif kind == ItemKind.tool.value:
                entry["tool_description"] = spec.get("description", "")
            shown.append(entry)
        return shown


def registry_view(session: Session) -> RegistryView:
    view = RegistryView()
    rows = session.execute(
        select(RegistryItem, RegistryItemVersion)
        .join(RegistryItemVersion, RegistryItemVersion.item_id == RegistryItem.id)
        .where(RegistryItemVersion.status == ItemStatus.published)
    ).all()
    for item, ver in rows:
        view.published[(item.kind.value, item.name, ver.version)] = ver.spec
        view.descriptions[(item.kind.value, item.name)] = item.description
    view.agent_names = set(session.scalars(select(Agent.name)))
    live = set(session.scalars(
        select(Agent.name).join(AgentVersion, AgentVersion.agent_id == Agent.id)
        .where(AgentVersion.status != AgentStatus.deprecated)
    ))  # fmt: skip
    with_versions = set(session.scalars(select(Agent.name).join(AgentVersion, AgentVersion.agent_id == Agent.id)))
    view.retired_agent_names = with_versions - live
    view.manifests = [Manifest.model_validate(m) for m in session.scalars(select(AgentVersion.manifest))]
    return view


# ------------------------------------------------------------- draft checks


def name_problems(name: str, existing: set[str], retired: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """`existing`: every agent name (exact reuse is refused, deprecated agents included). `retired`:
    agents with only deprecated versions, left out of the "contains an existing name" check."""
    if not NAME_RE.match(name) or "__" in name:
        return [f"name '{name}' must be snake_case, 3 to 64 characters and end with '_agent'"]
    if name in existing:
        return [f"name '{name}' is already taken by an existing agent; choose a name for the new capability"]
    problems = []
    base = name[: -len("_agent")]
    tokens = base.split("_")
    edition = [t for t in tokens if EDITION_RE.match(t) or t in EDITION_WORDS]
    if edition:
        problems.append(
            f"name '{name}' looks like a new edition of something ({', '.join(edition)}); name what "
            f"the agent makes, without version words or numbers"
        )
    padded = f"_{base}_"
    for other in sorted(existing - retired):
        if not other.endswith("_agent"):
            continue
        other_base = other[: -len("_agent")]
        if f"_{other_base}_" in padded or f"_{base}_" in f"_{other_base}_":
            problems.append(
                f"name '{name}' looks like a variant of the existing agent '{other}'; choose a "
                f"distinct name"
            )
    return problems


def _empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (dict, list)):
        return not value or all(_empty(v) for v in (value.values() if isinstance(value, dict) else value))
    return False


def check_draft(draft: FactoryDraft, gap: GapSpec, view: RegistryView) -> list[str]:
    """Every way the draft breaks the rules, worded for the model to act on."""
    problems: list[str] = []
    known_tools = view.all_tools()
    missing = [t.name for t in draft.missing_tools]
    for name in missing:
        if name in known_tools:
            problems.append(
                f"missing_tools: '{name}' exists in the registry, so it is not missing; leave it out "
                f"(agents made by the factory use no tools)"
            )
    if draft.requires_new_tool:
        if not missing:
            problems.append("requires_new_tool is true, so missing_tools must name the tools")
        return problems  # nothing will be created; the rest does not matter

    problems += name_problems(draft.name, view.agent_names, view.retired_agent_names)
    m = draft.manifest
    if not m.inputs:
        problems.append("manifest.inputs is empty")
    if not m.outputs:
        problems.append("manifest.outputs is empty")
    for side, fields in (("inputs", m.inputs), ("outputs", m.outputs)):
        names = [f.name for f in fields]
        for n in sorted({n for n in names if names.count(n) > 1}):
            problems.append(f"manifest.{side}: '{n}' appears more than once")
        for n in names:
            if not FIELD_RE.match(n):
                problems.append(f"manifest.{side}: '{n}' must be snake_case")
    out_names = {f.name for f in m.outputs}
    in_names = {f.name for f in m.inputs}
    for n in gap.required_outputs:
        if n not in out_names:
            problems.append(f"manifest.outputs must include the gap's required output '{n}'")
    for n in gap.required_inputs:
        if n not in in_names:
            problems.append(f"manifest.inputs must include the gap's required input '{n}'")

    bound_skills: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for b in draft.bindings:
        key = (b.kind, b.name)
        if key in seen:
            problems.append(f"bindings: {b.kind} '{b.name}' is bound more than once")
        seen.add(key)
        spec = view.published.get((b.kind, b.name, b.version))
        if spec is None:
            problems.append(
                f"bindings: {b.kind} '{b.name}' v{b.version} is not a published registry item; bind "
                f"only items from the published list"
            )
            continue
        if b.kind in (ItemKind.mcp_server.value, ItemKind.tool.value):
            problems.append(
                f"bindings: remove {b.kind} '{b.name}': agents made by the factory deliver parameter "
                f"specifications only and are never bound to an MCP server or a tool; name a tool the "
                f"agent would need in missing_tools"
            )
        else:
            bound_skills.add(b.name)
    if m.tools:
        problems.append(
            f"manifest.tools must be empty: agents made by the factory use no tools; move {list(m.tools)} "
            f"to missing_tools, each with why it is needed"
        )
    for s in m.skills:
        if s not in bound_skills:
            problems.append(f"manifest.skills: '{s}' is not a bound published skill")

    candidate = to_manifest(draft)
    if candidate in view.manifests:
        problems.append("the manifest is identical to an existing agent's manifest")

    keys = set(draft.test_case.inputs)
    if keys != in_names:
        if in_names - keys:
            problems.append(f"test_case.inputs is missing {sorted(in_names - keys)}")
        if keys - in_names:
            problems.append(f"test_case.inputs has {sorted(keys - in_names)}, which are not declared inputs")
    for k, v in draft.test_case.inputs.items():
        if k in in_names and _empty(v):
            problems.append(f"test_case.inputs['{k}'] is empty; give a realistic value")
    if len(draft.instructions_markdown) > INSTRUCTIONS_MAX_CHARS:
        problems.append(f"instructions_markdown is longer than {INSTRUCTIONS_MAX_CHARS} characters")
    return problems


def to_manifest(draft: FactoryDraft) -> Manifest:
    m = draft.manifest
    io = lambda fields: [IOField(name=f.name, type=f.type, description=f.description) for f in fields]  # noqa: E731
    return Manifest(
        summary=m.summary, inputs=io(m.inputs), outputs=io(m.outputs),
        tools=list(m.tools), skills=list(m.skills), tags=list(m.tags),
    )  # fmt: skip


def draft_messages(
    system_prompt: str, gap: GapSpec, view: RegistryView
) -> list[dict[str, Any]]:
    content = "\n\n".join(
        [
            "Capability gap:\n" + json.dumps(gap.model_dump(), indent=1, ensure_ascii=False),
            "Published registry items. Bind skills only; MCP servers and their declared tools are "
            "listed so you know which tools exist, never to bind:\n"
            + json.dumps(view.catalogue(), indent=1, ensure_ascii=False),
            "Existing agents (never reuse, extend or number these names):\n"
            + json.dumps(sorted(view.agent_names)),
            "Output and input types allowed: number, integer, string, boolean, object, list.",
        ]
    )
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": content}]


# ------------------------------------------------------------------ auto-test


def build_case(gap: dict[str, Any], test_inputs: dict[str, Any]) -> dict[str, Any]:
    return {"request": gap["capability"], "reason": gap["reason"], "inputs": test_inputs}


def output_model(outputs: Sequence[IOField]) -> type[BaseModel]:
    """The reply format: every declared output, typed and required in the JSON schema the model is
    held to. Values are kept exactly as sent (no coercion), so the checks see the raw reply."""
    fields: dict[str, Any] = {
        f"f{i}": (
            Any,
            Field(
                default=None,
                alias=o.name,
                description=o.description or None,
                json_schema_extra={"type": JSON_TYPES.get(o.type, "string")},
            ),
        )
        for i, o in enumerate(outputs)
    }
    config = ConfigDict(
        extra="allow",
        populate_by_name=True,
        protected_namespaces=(),
        json_schema_extra={"required": [o.name for o in outputs]},
    )
    return create_model("AgentOutput", __config__=config, **fields)


def _type_ok(kind: str, value: Any) -> bool:
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if kind == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer()
        )
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "list":
        return isinstance(value, list)
    return value is not None


def check_output(outputs: Sequence[IOField], data: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per declared output and check: present, type, not empty."""
    checks: list[dict[str, Any]] = []
    for o in outputs:
        present = o.name in data
        checks.append({"field": o.name, "check": "present", "ok": present,
                       "detail": None if present else f"output '{o.name}' is missing"})  # fmt: skip
        if not present:
            continue
        value = data[o.name]
        typed = _type_ok(o.type, value)
        checks.append({
            "field": o.name, "check": "type", "ok": typed,
            "detail": None if typed else f"output '{o.name}' must be {o.type}, got {type(value).__name__}",
        })  # fmt: skip
        filled = not _empty(value)
        checks.append({"field": o.name, "check": "not_empty", "ok": filled,
                       "detail": None if filled else f"output '{o.name}' is empty"})  # fmt: skip
    return checks


def test_messages(instructions: str, case: dict[str, Any], outputs: Sequence[IOField]) -> list[dict[str, Any]]:
    fields = "\n".join(f"- {o.name} ({o.type}): {o.description}" for o in outputs)
    content = (
        f"Request: {case['request']}\nReason: {case['reason']}\n\nInputs:\n"
        + json.dumps(case["inputs"], indent=1, ensure_ascii=False)
        + f"\n\nReply with one JSON object that has exactly these fields, every value filled in:\n{fields}"
    )
    return [{"role": "system", "content": instructions}, {"role": "user", "content": content}]


@dataclass
class TestRun:
    passed: bool
    details: dict[str, Any]


def run_auto_test(
    session: Session,
    llm: LLMClient,
    ver: AgentVersion,
    case: dict[str, Any],
    audit: AuditContext,
) -> TestRun:
    """Run the agent's own instructions on the case with the worker model. Raises LLMUnreachable only
    when Ollama cannot be connected to; a reply that fails the checks is a failed test. An Ollama HTTP
    error or read timeout uses up one of the same attempts (1 + llm_max_retries in all)."""
    settings = get_settings()
    outputs = Manifest.model_validate(ver.manifest).outputs
    doc = session.get(MarkdownDoc, ver.prompt_doc_id)
    instructions = markdown_service.get_version(session, doc, ver.prompt_version).content
    attempts: list[dict[str, Any]] = []

    def validate(parsed: BaseModel, is_last: bool) -> list[str]:
        data = parsed.model_dump(by_alias=True, exclude_unset=True)
        checks = check_output(outputs, data)
        attempts.append({"output": data, "checks": checks})
        return [c["detail"] for c in checks if not c["ok"]]

    started = time.perf_counter()
    error = None
    model = llm.model_for(ModelTier.worker)
    budget = 1 + settings.llm_max_retries
    used = 0
    transport_errors: list[str] = []
    while True:
        try:
            result = llm.chat_structured(
                test_messages(instructions, case, outputs),
                ModelTier.worker,
                output_model(outputs),
                think=False,
                audit=audit,
                num_ctx=TEST_NUM_CTX,
                validate=validate,
                timeout=settings.planner_timeout_seconds,
                max_attempts=budget - used,
            )
            model, n_attempts, raw = result.model, used + result.attempts, result.content
            break
        except LLMOutputError as exc:
            error, n_attempts, raw = str(exc), budget, None
            break
        except LLMUnreachable:
            raise
        except LLMError as exc:  # HTTP 5xx, read timeout, unreadable reply: one failed attempt
            used += exc.completed_attempts + 1
            transport_errors.append(str(exc))
            if used >= budget:
                error, n_attempts, raw = f"no valid reply after {budget} attempts; last: {exc}", budget, None
                break
    passed = error is None
    last = attempts[-1] if attempts else {"output": None, "checks": []}
    details = {
        "case": case,
        "model": model,
        "think": False,
        "attempts": n_attempts,
        "attempt_results": attempts,
        "raw_output": raw if raw is not None else json.dumps(last["output"]) if last["output"] is not None else None,
        "checks": last["checks"],
        "error": error,
        "transport_errors": transport_errors,
        "latency_ms": round((time.perf_counter() - started) * 1000),
    }
    return TestRun(passed, details)


# ------------------------------------------------------------------- requests


def get_request(session: Session, request_id: uuid.UUID, *, lock: bool = False) -> AgentFactoryRequest:
    req = session.get(AgentFactoryRequest, request_id, with_for_update=lock)
    if req is None:
        raise NotFound(f"Agent factory request {request_id} not found")
    return req


def list_requests(session: Session, *, status: str | None = None, limit: int = 50) -> list[AgentFactoryRequest]:
    q = select(AgentFactoryRequest).order_by(AgentFactoryRequest.created_at.desc(), AgentFactoryRequest.id)
    if status is not None:
        q = q.where(AgentFactoryRequest.status == status)
    return list(session.scalars(q.limit(limit)))


def _find_for_gap(session: Session, plan_id: uuid.UUID, gap_id: str) -> AgentFactoryRequest | None:
    return session.scalar(
        select(AgentFactoryRequest).where(
            AgentFactoryRequest.plan_id == plan_id, AgentFactoryRequest.gap_id == gap_id
        )
    )


def _gap_from_plan(session: Session, plan_id: uuid.UUID, gap_id: str) -> tuple[GapSpec, dict[str, Any]]:
    plan = planner_service.get_plan(session, plan_id)
    for g in plan.plan.get("gaps", []):
        if g.get("gap_id") == gap_id:
            spec = GapSpec(**{k: g[k] for k in GapSpec.model_fields})
            return spec, {"verdict": g.get("verdict"), "closest_existing": g.get("closest_existing")}
    raise NotFound(f"Plan {plan_id} has no gap '{gap_id}'")


def warnings_for(req: AgentFactoryRequest) -> list[str]:
    source = req.gap_spec.get("planner") or {}
    if source.get("verdict") == "likely_covered":
        closest = source.get("closest_existing") or {}
        return [
            f"The planner marked this gap likely_covered (closest '{closest.get('agent_name')}', "
            f"similarity {closest.get('similarity')}); the duplicate check decides."
        ]
    return []


def describe(session: Session, req: AgentFactoryRequest) -> str:
    agent = session.get(Agent, req.agent_id) if req.agent_id else None
    label = f"'{agent.name}' v{req.agent_version}" if agent else ""
    dup = req.duplicate_check or {}
    if req.status == "duplicate_found":
        how = " (confirmed by the duplicate judge)" if dup.get("method") == "judge" else ""
        return (
            f"Use the existing agent '{dup.get('agent_name')}' (similarity {dup.get('similarity')}){how}. "
            f"No agent was created."
        )
    if req.status == "needs_tool":
        tools = ", ".join(t["name"] for t in (req.decision or {}).get("missing_tools", []))
        return f"No agent was created: the outputs need tools the registry does not have ({tools})."
    if req.status == "testing":
        return f"Agent {label} was drafted; its auto-test has not finished."
    if req.status == "test_failed":
        return f"Agent {label} failed its auto-test, so it cannot be published. Reject it to retire it."
    if req.status == "awaiting_signoff":
        return (
            f"Agent {label} passed its auto-test and waits for sign-off: POST "
            f"/api/v1/agent-factory/requests/{req.id}/approve or /reject."
        )
    if req.status == "published":
        d = req.decision or {}
        who = f"approved by {d['approved_by']}" if d.get("approved_by") else f"auto-approved under policy {SIGNOFF_POLICY_KEY}=false"
        return f"Agent {label} is published ({who})."
    if req.status == "rejected":
        return f"Agent {label} was rejected by {(req.decision or {}).get('rejected_by')} and retired."
    if req.status == "failed":
        retry = "POST the same plan_id and gap_id again to retry" if req.plan_id else "POST the gap again to retry"
        return f"The request failed: {req.error}. {retry}."
    return "Received."


def to_out(session: Session, req: AgentFactoryRequest) -> dict[str, Any]:
    agent = session.get(Agent, req.agent_id) if req.agent_id else None
    return {
        "id": req.id, "status": req.status, "message": describe(session, req),
        "warnings": warnings_for(req), "plan_id": req.plan_id, "gap_id": req.gap_id,
        "gap_spec": req.gap_spec, "agent_id": req.agent_id, "agent_name": agent.name if agent else None,
        "agent_version": req.agent_version, "duplicate_check": req.duplicate_check,
        "provenance": req.provenance, "decision": req.decision, "error": req.error,
        "run_id": req.run_id, "created_by": req.created_by, "created_at": req.created_at,
        "updated_at": req.updated_at,
    }  # fmt: skip


class _Flow:
    """One pass of a request, from wherever it stands, with its audit context."""

    def __init__(self, session: Session, req: AgentFactoryRequest, llm: LLMClient, rules: Rules,
                 parent_event_id: uuid.UUID, docs: dict[str, tuple[str, int]]) -> None:  # fmt: skip
        self.session, self.req, self.llm, self.rules = session, req, llm, rules
        self.parent, self.docs = parent_event_id, docs
        self.gap = GapSpec(**{k: req.gap_spec[k] for k in GapSpec.model_fields})

    @property
    def audit(self) -> AuditContext:
        return AuditContext(self.session, self.req.run_id, self.parent, FACTORY)

    def event(self, event_type: str, *, status: EventStatus = EventStatus.ok, actor: Actor = FACTORY,
              **fields: Any) -> uuid.UUID:  # fmt: skip
        return audit_service.record(
            self.session, event_type, actor, run_id=self.req.run_id, parent_event_id=self.parent,
            subject_type="agent_factory_request", subject_id=str(self.req.id), status=status, **fields,
        ).id  # fmt: skip

    def finish(self, status: RunStatus, actor: Actor = FACTORY) -> None:
        run = run_service.get_run(self.session, self.req.run_id)
        if run.status not in run_service.TERMINAL:
            run_service.finish_run(
                self.session, self.req.run_id, status,
                {"factory_request_id": str(self.req.id), "status": self.req.status}, actor=actor,
            )  # fmt: skip

    def fail(self, stage: str, exc: Exception, error: ServiceError) -> NoReturn:
        self.session.rollback()  # drop anything half-written in this stage
        retired = self._retire_draft(f"agent factory request failed at the {stage}: {exc}")
        _set(self.req, status="failed", error=f"{stage}: {exc}")
        self.event(
            ev.FACTORY_REQUEST_FAILED, status=EventStatus.error,
            output={"stage": stage, "error": str(exc), "error_type": type(exc).__name__, "retired": retired},
        )  # fmt: skip
        self.finish(RunStatus.failed)
        self.session.commit()  # the request's session rolls back on errors; keep the record
        raise error from exc

    def _retire_draft(self, reason: str) -> dict[str, Any] | None:
        """A request that fails after its agent version exists must not leave it in draft/testing,
        where later requests would find it as a duplicate: retire it (audited)."""
        req = self.req
        if req.agent_id is None or req.agent_version is None:
            return None
        agent = agent_service.get_agent(self.session, req.agent_id)
        ver = agent_service.get_version(self.session, agent, req.agent_version)
        if ver.status not in agent_service.EDITABLE:
            return None
        agent_service.retire_unreleased(self.session, agent, ver.version, reason[:1000], actor=FACTORY, run_id=req.run_id)
        return {"agent": agent.name, "version": ver.version, "status": "deprecated"}

    # ---- 1. duplicate check
    def check_duplicates(self, ranked: list[Candidate], not_compared: list[str]) -> bool:
        r = self.rules
        top = ranked[:TOP_SHOWN]
        best = ranked[0] if ranked else None
        result: dict[str, Any] = {
            "compared_agents": len(ranked),
            "not_compared": not_compared,
            "top": [c.brief() for c in top],
            "thresholds": {
                "agent_factory_duplicate_similarity": r.agent_factory_duplicate_similarity,
                "agent_factory_judge_min_similarity": r.agent_factory_judge_min_similarity,
            },
            "judge": None,
        }
        reasoning = None
        if best is not None and best.similarity >= r.agent_factory_duplicate_similarity:
            result.update(band="duplicate", method="embedding", verdict="duplicate",
                          agent_name=best.agent_name, similarity=round(best.similarity, 4))  # fmt: skip
        elif best is not None and best.similarity >= r.agent_factory_judge_min_similarity:
            band = [c for c in ranked if c.similarity >= r.agent_factory_judge_min_similarity][:JUDGE_CANDIDATES]
            content, version = self.docs[JUDGE_PROMPT_DOC]
            settings = get_settings()
            try:
                res = self.llm.chat_structured(
                    judge_messages(content, self.gap, band), ModelTier.planner, JudgeVerdict,
                    think=False, audit=self.audit, num_ctx=settings.planner_num_ctx,
                    validate=lambda v, last: check_verdict(v, band),
                    timeout=settings.planner_timeout_seconds,
                )  # fmt: skip
            except LLMOutputError as exc:
                self.fail("duplicate judge", exc, BadGateway(f"The duplicate judge gave no valid verdict: {exc}"))
            except LLMError as exc:
                self.fail("duplicate judge", exc, Unavailable(f"The duplicate judge is unavailable: {exc}"))
            v = res.parsed
            reasoning = v.reasoning
            result["judge"] = {
                "candidates": [c.agent_name for c in band], "duplicate": v.duplicate,
                "agent_name": v.agent_name if v.duplicate else None, "reasoning": v.reasoning,
                "model": res.model, "prompt_doc": {"name": JUDGE_PROMPT_DOC, "version": version},
            }  # fmt: skip
            if v.duplicate:
                chosen = next(c for c in band if c.agent_name == v.agent_name)
                result.update(band="judge", method="judge", verdict="duplicate",
                              agent_name=chosen.agent_name, similarity=round(chosen.similarity, 4))  # fmt: skip
            else:
                result.update(band="judge", method="judge", verdict="new", agent_name=None,
                              similarity=round(best.similarity, 4))  # fmt: skip
        else:
            result.update(band="new", method="embedding", verdict="new", agent_name=None,
                          similarity=round(best.similarity, 4) if best else None)  # fmt: skip
        duplicate = result["verdict"] == "duplicate"
        _set(self.req, duplicate_check=result)
        self.event(ev.FACTORY_DUPLICATE_CHECKED, inputs={"gap_text": gap_text(self.gap)},
                   reasoning=reasoning, output=result)  # fmt: skip
        if duplicate:
            _set(self.req, status="duplicate_found")
            self.finish(RunStatus.succeeded)
        self.session.commit()
        return duplicate

    # ---- 2. draft
    def draft(self, requested_by: str) -> bool:
        content, doc_version = self.docs[FACTORY_PROMPT_DOC]
        settings = get_settings()
        view = registry_view(self.session)
        self.session.commit()  # end the read transaction before the model call
        try:
            res = self.llm.chat_structured(
                draft_messages(content, self.gap, view), ModelTier.planner, FactoryDraft,
                think=False, audit=self.audit, num_ctx=settings.planner_num_ctx,
                validate=lambda d, last: check_draft(d, self.gap, registry_view(self.session)),
                timeout=settings.planner_timeout_seconds,
            )  # fmt: skip
        except LLMOutputError as exc:
            self.fail("draft", exc, BadGateway(f"The factory model gave no valid agent draft: {exc}"))
        except LLMError as exc:
            self.fail("draft", exc, Unavailable(f"The factory model is unavailable: {exc}"))
        d: FactoryDraft = res.parsed
        missing = [t.model_dump() for t in d.missing_tools]
        if d.requires_new_tool:
            _set(self.req, status="needs_tool", decision={"missing_tools": missing, "reasoning": d.reasoning})
            self.event(ev.FACTORY_REQUEST_NEEDS_TOOL, status=EventStatus.blocked, reasoning=d.reasoning,
                       output={"missing_tools": missing, "model": res.model, "attempts": res.attempts})  # fmt: skip
            self.finish(RunStatus.blocked)
            self.session.commit()
            return False

        manifest = to_manifest(d)
        # The embedding is part of what makes the agent findable: check the service first.
        if embedding_service.embed_text(embedding_service.manifest_to_text(manifest)) is None:
            self.fail("draft", Unavailable("the embedding service did not answer"),
                      Unavailable("Could not embed the new agent's manifest; Ollama is unreachable"))  # fmt: skip
        req = self.req
        provenance: dict[str, Any] = {
            "origin": "agent-factory",
            "created_by": FACTORY.name,
            "requested_by": requested_by,
            "created_at": _now(),
            "factory_request_id": str(req.id),
            "plan_id": str(req.plan_id) if req.plan_id else None,
            "gap_id": req.gap_id,
            "gap_reason": self.gap.reason,
            "gap_spec": self.gap.model_dump(),
            "model": res.model,
            "factory_prompt_doc": {"name": FACTORY_PROMPT_DOC, "version": doc_version},
            "duplicate_check": req.duplicate_check,
            "missing_tools": missing,
            "validation_case": build_case(self.gap.model_dump(), d.test_case.inputs),
        }
        try:
            agent = agent_service.create_agent(self.session, d.name, d.description, actor=FACTORY, run_id=req.run_id)
            ver = agent_service.create_version(
                self.session, agent, d.instructions_markdown, manifest,
                [Binding(kind=ItemKind(b.kind), name=b.name, version=b.version) for b in d.bindings],
                ModelTier.worker, provenance, actor=FACTORY, run_id=req.run_id,
            )  # fmt: skip
            if not ver.has_embedding:
                agent_service.reembed(self.session, agent, ver.version, actor=FACTORY, run_id=req.run_id)
            agent_service.transition(self.session, agent, ver.version, AgentStatus.testing, actor=FACTORY, run_id=req.run_id)
        except ServiceError as exc:
            self.fail("create agent", exc, exc)
        near = [
            c.brief() for c in score_agents(self.session, list(ver.manifest_embedding), exclude_agent=agent.id)[0]
            if c.similarity >= self.rules.agent_factory_duplicate_similarity
        ]
        warnings = [
            f"the new manifest is {c['similarity']:.2f} similar to '{c['agent_name']}'" for c in near
        ]
        self.event(
            ev.FACTORY_DRAFT_GENERATED, reasoning=d.reasoning,
            inputs={"prompt_doc": {"name": FACTORY_PROMPT_DOC, "version": doc_version}},
            output={
                "agent_id": str(agent.id), "agent_name": agent.name, "version": ver.version,
                "description": d.description, "manifest": ver.manifest, "bindings": ver.bindings,
                "missing_tools": missing, "test_case": d.test_case.inputs, "warnings": warnings,
                "model": res.model, "attempts": res.attempts,
            },
        )  # fmt: skip
        if warnings:
            agent_service.add_provenance(self.session, agent, ver.version, {"warnings": warnings},
                                         actor=FACTORY, run_id=req.run_id)  # fmt: skip
        _set(req, status="testing", agent_id=agent.id, agent_version=ver.version, provenance=dict(ver.provenance))
        self.session.commit()
        return True

    # ---- 3. auto-test, 4. sign-off or auto-approval
    def test_and_release(self) -> None:
        req = self.req
        agent = agent_service.get_agent(self.session, req.agent_id)
        ver = agent_service.get_version(self.session, agent, req.agent_version)
        case = ver.provenance["validation_case"]
        self.session.commit()
        try:
            run = run_auto_test(self.session, self.llm, ver, case, self.audit)
        except LLMUnreachable as exc:
            self.fail("auto-test", exc, Unavailable(f"The worker model is unavailable for the auto-test: {exc}"))
        total = len(run.details["checks"])
        ok = sum(c["ok"] for c in run.details["checks"])
        notes = f"agent factory auto-test: {ok}/{total} checks passed" + (
            "" if run.passed else f" ({run.details['error'] or 'checks failed'})"
        )
        agent_service.record_test_result(self.session, agent, ver.version, run.passed, notes[:500],
                                         actor=FACTORY, run_id=req.run_id, details=run.details)  # fmt: skip
        event_id = self.event(
            ev.FACTORY_TEST_COMPLETED, status=EventStatus.ok if run.passed else EventStatus.blocked,
            inputs={"case": case, "agent": agent.name, "version": ver.version},
            output={"passed": run.passed, "checks": run.details["checks"], "raw_output": run.details["raw_output"],
                    "attempts": run.details["attempts"], "model": run.details["model"], "error": run.details["error"]},
        )  # fmt: skip
        agent_service.add_provenance(
            self.session, agent, ver.version,
            {"test": {"passed": run.passed, "recorded_at": ver.test_result["recorded_at"],
                      "factory_event_id": str(event_id), "checks_passed": f"{ok}/{total}"}},
            actor=FACTORY, run_id=req.run_id,
        )  # fmt: skip
        if not run.passed:
            _set(req, status="test_failed", provenance=dict(ver.provenance))
            self.finish(RunStatus.failed)
            self.session.commit()
            return
        if self.rules.agent_factory_require_signoff:
            self.event(ev.FACTORY_SIGNOFF_REQUESTED,
                       output={"policy": {SIGNOFF_POLICY_KEY: True}, "agent": agent.name, "version": ver.version})  # fmt: skip
            _set(req, status="awaiting_signoff", provenance=dict(ver.provenance))
            self.session.commit()
            return
        signoff = {"auto_approved_under_policy": f"{SIGNOFF_POLICY_KEY}=false", "policy_key": SIGNOFF_POLICY_KEY, "at": _now()}
        agent_service.add_provenance(self.session, agent, ver.version, {"signoff": signoff}, actor=FACTORY, run_id=req.run_id)
        agent_service.transition(self.session, agent, ver.version, AgentStatus.published, actor=FACTORY, run_id=req.run_id)
        self.event(ev.FACTORY_AGENT_AUTO_APPROVED,
                   inputs={"policy": SIGNOFF_POLICY_KEY, "value": False},
                   output={"agent": agent.name, "version": ver.version, "status": "published"})  # fmt: skip
        _set(req, status="published", provenance=dict(ver.provenance), decision={"auto_approved_under_policy": SIGNOFF_POLICY_KEY, "at": signoff["at"]})
        self.finish(RunStatus.succeeded)
        self.session.commit()


def create_request(
    session: Session,
    actor: Actor,
    *,
    plan_id: uuid.UUID | None = None,
    gap_id: str | None = None,
    gap: GapSpec | None = None,
    llm: LLMClient | None = None,
) -> tuple[AgentFactoryRequest, bool]:
    """Run a factory request to its next resting state. Returns (request, created_or_resumed).

    The same plan gap always maps to the same request: a request that exists is returned as it is,
    and a failed one is resumed where it stopped (reusing its agent, if one was created). COMMITS the
    session several times; see the module docstring."""
    planner = None
    existing = None
    if plan_id is not None:
        assert gap_id is not None
        gap, planner = _gap_from_plan(session, plan_id, gap_id)
        existing = _find_for_gap(session, plan_id, gap_id)
        if existing is not None and existing.status != "failed":
            return existing, False
    assert gap is not None
    rules = current_rules().rules
    docs = {name: _doc(session, name) for name in (FACTORY_PROMPT_DOC, JUDGE_PROMPT_DOC)}
    # A failed request resumes at the auto-test only while its version is unreleased; one whose
    # version was retired when it failed starts over from the duplicate check (a new draft).
    resume_test = (
        existing is not None
        and existing.agent_id is not None
        and existing.agent_version is not None
        and _released(session, existing)[1].status in agent_service.EDITABLE
    )

    ranked: list[Candidate] = []
    not_compared: list[str] = []
    if not resume_test:  # embedding before the first event takes the audit lock
        vec = embedding_service.embed_text(gap_text(gap))
        if vec is None:
            raise Unavailable("Could not embed the gap: the Ollama embedding service is unreachable")
        ranked, not_compared = score_agents(session, vec)

    run = run_service.create_run(session, f"agent factory: {gap.capability}", actor=actor)
    run_service.set_status(session, run.id, RunStatus.running)
    previous_run = None
    if existing is None:
        gap_spec = {**gap.model_dump(), "planner": planner}
        req = AgentFactoryRequest(
            plan_id=plan_id, gap_id=gap_id, gap_spec=gap_spec, status="pending",
            run_id=run.id, created_by=actor.name, created_at=utcnow(), updated_at=utcnow(),
        )  # fmt: skip
        session.add(req)
        session.flush()
    else:
        req, previous_run = existing, existing.run_id
        _set(req, run_id=run.id, error=None, status="testing" if resume_test else "pending")
        if not resume_test:
            _set(req, agent_id=None, agent_version=None)
    created = audit_service.record(
        session, ev.FACTORY_REQUEST_CREATED, actor, run_id=run.id,
        parent_event_id=run_service.root_event_id(session, run.id),
        subject_type="agent_factory_request", subject_id=str(req.id),
        inputs={
            "gap_spec": req.gap_spec, "plan_id": str(plan_id) if plan_id else None, "gap_id": gap_id,
            "resumed_from_run": str(previous_run) if previous_run else None,
            "prompt_docs": {name: v for name, (_, v) in docs.items()},
            "policy": {SIGNOFF_POLICY_KEY: rules.agent_factory_require_signoff},
        },
        output={"status": req.status},
    )  # fmt: skip
    session.commit()

    flow = _Flow(session, req, llm or get_llm_client(), rules, created.id, docs)
    if not resume_test:
        if flow.check_duplicates(ranked, not_compared):
            return flow.req, True
        if not flow.draft(actor.name):
            return flow.req, True
    flow.test_and_release()
    return flow.req, True


# --------------------------------------------------------------------- sign-off


def _released(session: Session, req: AgentFactoryRequest) -> tuple[Agent, AgentVersion]:
    agent = agent_service.get_agent(session, req.agent_id)
    return agent, agent_service.get_version(session, agent, req.agent_version)


def approve(session: Session, request_id: uuid.UUID, approved_by: str, note: str = "") -> AgentFactoryRequest:
    """Publish the request's agent through the registry's normal gate, on a human's word."""
    req = get_request(session, request_id, lock=True)
    approver = Actor.user(approved_by)
    flow_parent = _created_event_id(session, req)
    if req.status == "test_failed":
        agent, ver = _released(session, req)
        try:  # the gate refuses it; let it say why, and keep the refusal on record
            agent_service.transition(session, agent, ver.version, AgentStatus.published, actor=approver, run_id=req.run_id)
        except Conflict as exc:
            audit_service.record(
                session, ev.FACTORY_AGENT_APPROVED, approver, run_id=req.run_id, parent_event_id=flow_parent,
                subject_type="agent_factory_request", subject_id=str(req.id), status=EventStatus.blocked,
                inputs={"approved_by": approved_by, "note": note}, output={"refused": str(exc)},
            )  # fmt: skip
            session.commit()
            raise
        raise Conflict("The agent's test failed but the registry gate let it through")  # pragma: no cover
    if req.status != "awaiting_signoff":
        raise Conflict(f"Request {req.id} is {req.status}; only a request awaiting sign-off can be approved")
    agent, ver = _released(session, req)
    at = _now()
    agent_service.add_provenance(session, agent, ver.version,
                                 {"signoff": {"approved_by": approved_by, "note": note, "at": at}},
                                 actor=approver, run_id=req.run_id)  # fmt: skip
    agent_service.transition(session, agent, ver.version, AgentStatus.published, actor=approver, run_id=req.run_id)
    audit_service.record(
        session, ev.FACTORY_AGENT_APPROVED, approver, run_id=req.run_id, parent_event_id=flow_parent,
        subject_type="agent_factory_request", subject_id=str(req.id),
        inputs={"approved_by": approved_by, "note": note},
        output={"agent": agent.name, "version": ver.version, "status": "published"},
    )  # fmt: skip
    _set(req, status="published", provenance=dict(ver.provenance),
         decision={"approved_by": approved_by, "note": note, "at": at})  # fmt: skip
    run = run_service.get_run(session, req.run_id)
    if run.status not in run_service.TERMINAL:
        run_service.finish_run(session, req.run_id, RunStatus.succeeded,
                               {"factory_request_id": str(req.id), "status": "published"}, actor=approver)  # fmt: skip
    return req


def reject(session: Session, request_id: uuid.UUID, rejected_by: str, reason: str) -> AgentFactoryRequest:
    """Retire the request's agent for good: it never becomes published, and stays in the history."""
    req = get_request(session, request_id, lock=True)
    unreleased = (
        req.status == "failed"
        and req.agent_id is not None
        and req.agent_version is not None
        and _released(session, req)[1].status in agent_service.EDITABLE
    )
    if req.status not in ("awaiting_signoff", "test_failed") and not unreleased:
        raise Conflict(
            f"Request {req.id} is {req.status}; only a request awaiting sign-off, with a failed test, or "
            f"failed with an agent version that was never released can be rejected"
        )
    rejecter = Actor.user(rejected_by)
    agent, ver = _released(session, req)
    at = _now()
    agent_service.add_provenance(session, agent, ver.version,
                                 {"signoff": {"rejected_by": rejected_by, "reason": reason, "at": at}},
                                 actor=rejecter, run_id=req.run_id)  # fmt: skip
    agent_service.retire_unreleased(session, agent, ver.version, f"rejected at sign-off: {reason}",
                                    actor=rejecter, run_id=req.run_id)  # fmt: skip
    audit_service.record(
        session, ev.FACTORY_AGENT_REJECTED, rejecter, run_id=req.run_id,
        parent_event_id=_created_event_id(session, req),
        subject_type="agent_factory_request", subject_id=str(req.id),
        inputs={"rejected_by": rejected_by, "reason": reason},
        output={"agent": agent.name, "version": ver.version, "status": "deprecated"},
    )  # fmt: skip
    _set(req, status="rejected", provenance=dict(ver.provenance),
         decision={"rejected_by": rejected_by, "reason": reason, "at": at})  # fmt: skip
    run = run_service.get_run(session, req.run_id)
    if run.status not in run_service.TERMINAL:
        run_service.finish_run(session, req.run_id, RunStatus.blocked,
                               {"factory_request_id": str(req.id), "status": "rejected"}, actor=rejecter)  # fmt: skip
    return req


def _created_event_id(session: Session, req: AgentFactoryRequest) -> uuid.UUID | None:
    """The request's factory.request.created event in its current run: later events nest under it."""
    events = audit_service.list_events(session, run_id=req.run_id, event_type=ev.FACTORY_REQUEST_CREATED, limit=1)
    return events[0].id if events else None
