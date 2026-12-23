from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session, aliased

from app.audit import events as ev
from app.audit.actor import SYSTEM, Actor
from app.models.agent import Agent, AgentVersion
from app.models.base import utcnow
from app.models.enums import AgentStatus, DocKind, ItemKind, ModelTier
from app.models.markdown import MarkdownDoc
from app.schemas.agents import Binding, Manifest
from app.services import audit_service, embedding_service, markdown_service, registry_service
from app.services.errors import Conflict, Invalid, NotFound, Unavailable

# Allowed lifecycle transitions.
TRANSITIONS: dict[AgentStatus, set[AgentStatus]] = {
    AgentStatus.draft: {AgentStatus.testing},
    AgentStatus.testing: {AgentStatus.published, AgentStatus.draft},
    AgentStatus.published: {AgentStatus.deprecated},
    AgentStatus.deprecated: set(),
}
EDITABLE = {AgentStatus.draft, AgentStatus.testing}


def prompt_doc_name(agent_name: str) -> str:
    return f"agent/{agent_name}/prompt"


# ---------------------------------------------------------------- agents


def get_agent(session: Session, agent_id: uuid.UUID, *, lock: bool = False) -> Agent:
    agent = session.get(Agent, agent_id, with_for_update=lock)
    if agent is None:
        raise NotFound(f"Agent {agent_id} not found")
    return agent


def find_agent(session: Session, name: str) -> Agent | None:
    return session.scalar(select(Agent).where(Agent.name == name))


def create_agent(
    session: Session,
    name: str,
    description: str = "",
    domain: str = "toothbrush_cad",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> Agent:
    if find_agent(session, name) is not None:
        raise Conflict(f"An agent named '{name}' already exists")
    agent = Agent(name=name, description=description, domain=domain)
    session.add(agent)
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_CREATED,
        actor,
        run_id=run_id,
        subject_type="agent",
        subject_id=str(agent.id),
        inputs={"name": name, "description": description, "domain": domain},
        output={"id": str(agent.id)},
    )
    return agent


def list_agents(
    session: Session, status: AgentStatus | None = None
) -> list[tuple[Agent, int | None, int | None]]:
    """Agents with (latest_version, latest_published_version). With `status`, only agents
    that have at least one version in that status."""
    latest = func.max(AgentVersion.version)
    latest_pub = func.max(AgentVersion.version).filter(AgentVersion.status == AgentStatus.published)
    q = (
        select(Agent, latest, latest_pub)
        .outerjoin(AgentVersion, AgentVersion.agent_id == Agent.id)
        .group_by(Agent.id)
        .order_by(Agent.name)
    )
    if status is not None:
        q = q.where(
            Agent.id.in_(select(AgentVersion.agent_id).where(AgentVersion.status == status))
        )
    return [(a, lv, lp) for a, lv, lp in session.execute(q).all()]


def agent_summary(session: Session, agent: Agent) -> tuple[Agent, int | None, int | None]:
    latest = func.max(AgentVersion.version)
    latest_pub = func.max(AgentVersion.version).filter(AgentVersion.status == AgentStatus.published)
    lv, lp = session.execute(
        select(latest, latest_pub).where(AgentVersion.agent_id == agent.id)
    ).one()
    return agent, lv, lp


# -------------------------------------------------------------- versions


def get_version(session: Session, agent: Agent, version: int) -> AgentVersion:
    found = session.scalar(
        select(AgentVersion).where(
            AgentVersion.agent_id == agent.id, AgentVersion.version == version
        )
    )
    if found is None:
        raise NotFound(f"Version {version} of agent '{agent.name}' not found")
    return found


def list_versions(session: Session, agent: Agent) -> list[AgentVersion]:
    return list(
        session.scalars(
            select(AgentVersion)
            .where(AgentVersion.agent_id == agent.id)
            .order_by(AgentVersion.version)
        )
    )


def _label(agent: Agent, ver: AgentVersion) -> str:
    return f"agent '{agent.name}' v{ver.version}"


def _pin_prompt(
    session: Session,
    agent: Agent,
    prompt_markdown: str,
    provenance_origin: str,
    actor: Actor,
    run_id: uuid.UUID | None,
) -> tuple[MarkdownDoc, int]:
    """Create/reuse the agent's prompt doc and pin a markdown version for this content.

    If the content equals the doc's latest version, that version is reused rather than
    adding a duplicate."""
    name = prompt_doc_name(agent.name)
    doc = markdown_service.get_doc_by_name(session, name)
    if doc is None:
        doc = markdown_service.create_doc(
            session, name, DocKind.agent_prompt, actor=actor, run_id=run_id
        )
    else:
        markdown_service.get_doc(session, doc.id, lock=True)
    latest = markdown_service.latest_version(session, doc)
    if latest is not None and latest.content_hash == markdown_service.hash_content(
        prompt_markdown
    ):
        return doc, latest.version
    author = "user" if provenance_origin == "human" else provenance_origin
    ver = markdown_service.add_version(
        session,
        doc,
        prompt_markdown,
        message=f"prompt for agent '{agent.name}'",
        author=author,
        actor=actor,
        run_id=run_id,
    )
    return doc, ver.version


def _check_bindings_unique(bindings: list[Binding]) -> None:
    seen: set[tuple[str, str]] = set()
    for b in bindings:
        key = (b.kind.value, b.name)
        if key in seen:
            raise Conflict(
                f"Duplicate binding for {b.kind.value} '{b.name}': bind each item once"
            )
        seen.add(key)


def create_version(
    session: Session,
    agent: Agent,
    prompt_markdown: str,
    manifest: Manifest,
    bindings: list[Binding],
    model_tier: ModelTier = ModelTier.worker,
    provenance: dict[str, Any] | None = None,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> AgentVersion:
    provenance = provenance or {"origin": "human"}
    _check_bindings_unique(bindings)
    # Embed before taking the row lock: the call can take seconds.
    embedding = embedding_service.embed_text(embedding_service.manifest_to_text(manifest))
    get_agent(session, agent.id, lock=True)
    doc, prompt_version = _pin_prompt(
        session, agent, prompt_markdown, str(provenance.get("origin", "human")), actor, run_id
    )
    latest = session.scalar(
        select(AgentVersion.version)
        .where(AgentVersion.agent_id == agent.id)
        .order_by(desc(AgentVersion.version))
        .limit(1)
    )
    ver = AgentVersion(
        agent_id=agent.id,
        version=(latest or 0) + 1,
        status=AgentStatus.draft,
        model_tier=model_tier,
        prompt_doc_id=doc.id,
        prompt_version=prompt_version,
        manifest=manifest.model_dump(mode="json"),
        bindings=[b.model_dump(mode="json") for b in bindings],
        test_result=None,
        provenance=provenance,
        manifest_embedding=embedding,
    )
    session.add(ver)
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_VERSION_CREATED,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={
            "agent": agent.name,
            "model_tier": model_tier.value,
            "prompt_doc_id": str(doc.id),
            "prompt_version": prompt_version,
            "manifest": ver.manifest,
            "bindings": ver.bindings,
            "provenance": provenance,
        },
        output={"version": ver.version, "status": ver.status.value, "has_embedding": ver.has_embedding},
    )
    return ver


def edit(
    session: Session,
    agent: Agent,
    version: int,
    *,
    prompt_markdown: str | None = None,
    manifest: Manifest | None = None,
    bindings: list[Binding] | None = None,
    model_tier: ModelTier | None = None,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> AgentVersion:
    """Edit a draft/testing version. Any edit clears the recorded test result, so a
    passing result can never be carried over to changed content."""
    ver = get_version(session, agent, version)
    if ver.status not in EDITABLE:
        raise Conflict(
            f"Cannot edit {_label(agent, ver)}: it is {ver.status.value}; only draft or "
            f"testing versions can be edited. Create a new version instead"
        )
    if bindings is not None:
        _check_bindings_unique(bindings)
    new_embedding: list[float] | None = None
    if manifest is not None:
        new_embedding = embedding_service.embed_text(embedding_service.manifest_to_text(manifest))
    if prompt_markdown is not None:
        doc, pinned = _pin_prompt(
            session,
            agent,
            prompt_markdown,
            str(ver.provenance.get("origin", "human")),
            actor,
            run_id,
        )
        ver.prompt_doc_id, ver.prompt_version = doc.id, pinned
    if manifest is not None:
        ver.manifest = manifest.model_dump(mode="json")
        ver.manifest_embedding = new_embedding
    if bindings is not None:
        ver.bindings = [b.model_dump(mode="json") for b in bindings]
    if model_tier is not None:
        ver.model_tier = model_tier
    had_test_result = ver.test_result is not None
    ver.test_result = None
    session.flush()
    changed: dict[str, Any] = {}
    if prompt_markdown is not None:
        changed["prompt_doc_id"] = str(ver.prompt_doc_id)
        changed["prompt_version"] = ver.prompt_version
    if manifest is not None:
        changed["manifest"] = ver.manifest
    if bindings is not None:
        changed["bindings"] = ver.bindings
    if model_tier is not None:
        changed["model_tier"] = model_tier.value
    audit_service.record(
        session,
        ev.AGENT_VERSION_PATCHED,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={"agent": agent.name, "version": ver.version, **changed},
        output={
            "version": ver.version,
            "status": ver.status.value,
            "test_result_cleared": had_test_result,
            "has_embedding": ver.has_embedding,
        },
    )
    return ver


def record_test_result(
    session: Session,
    agent: Agent,
    version: int,
    passed: bool,
    notes: str = "",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> AgentVersion:
    """`details` (optional) is stored as `test_result.details`: what was tested and what came out."""
    ver = get_version(session, agent, version)
    if ver.status not in EDITABLE:
        raise Conflict(
            f"Cannot record a test result on {_label(agent, ver)}: it is {ver.status.value}; "
            f"results can only be recorded while draft or testing"
        )
    result: dict[str, Any] = {"passed": passed, "notes": notes, "recorded_at": utcnow().isoformat()}
    if details is not None:
        result["details"] = details
    ver.test_result = result
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_VERSION_TEST_RESULT,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={"agent": agent.name, "version": ver.version, "passed": passed, "notes": notes},
        output={"test_result": ver.test_result},
    )
    return ver


def _publish_blockers(session: Session, agent: Agent, ver: AgentVersion) -> list[str]:
    problems: list[str] = []
    result = ver.test_result
    if not result:
        problems.append(
            f"no test result recorded for {_label(agent, ver)} (submit one with "
            f"passed=true via POST /api/v1/agents/{agent.id}/versions/{ver.version}/test-result)"
        )
    elif result.get("passed") is not True:
        problems.append(f"the recorded test result for {_label(agent, ver)} is not passing")
    bad: list[str] = []
    for b in ver.bindings:
        found = registry_service.find_published_version(
            session, ItemKind(b["kind"]), b["name"], b["version"]
        )
        if found is None:
            bad.append(f"{b['kind']} '{b['name']}' v{b['version']}")
    if bad:
        problems.append(
            "bindings must reference existing PUBLISHED registry item versions; "
            "not published or not found: " + ", ".join(bad)
        )
    return problems


def transition(
    session: Session,
    agent: Agent,
    version: int,
    to: AgentStatus,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> AgentVersion:
    """`reason`, optional, is kept in the audit event (for example why a version was deprecated)."""
    ver = get_version(session, agent, version)
    current = ver.status
    if current == AgentStatus.deprecated:
        raise Conflict(
            f"{_label(agent, ver).capitalize()} is deprecated and cannot be transitioned further"
        )
    problems: list[str] = []
    if to not in TRANSITIONS[current]:
        allowed = ", ".join(sorted(s.value for s in TRANSITIONS[current])) or "none"
        problems.append(
            f"illegal transition {current.value} -> {to.value} "
            f"(allowed from {current.value}: {allowed})"
        )
    if to == AgentStatus.published:
        problems.extend(_publish_blockers(session, agent, ver))
    if problems:
        raise Conflict(f"Cannot move {_label(agent, ver)} to {to.value}: " + "; ".join(problems))

    ver.status = to
    now = utcnow()
    if to == AgentStatus.published:
        ver.published_at = now
    elif to == AgentStatus.deprecated:
        ver.deprecated_at = now
    session.flush()
    out: dict[str, Any] = {"version": ver.version, "status": to.value}
    if to == AgentStatus.published:
        out["test_result"] = ver.test_result
    audit_service.record(
        session,
        ev.AGENT_VERSION_TRANSITION,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={
            "agent": agent.name,
            "version": ver.version,
            "from_status": current.value,
            "to_status": to.value,
            **({"reason": reason} if reason else {}),
        },
        output=out,
    )
    return ver


def retire_unreleased(
    session: Session,
    agent: Agent,
    version: int,
    reason: str,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> AgentVersion:
    """Move a version that was never published (draft or testing) to deprecated, for good.

    Not part of the transition table, so the transition endpoint does not offer it: it exists for a
    version that was rejected at sign-off (the agent factory). Deprecated is terminal."""
    ver = get_version(session, agent, version)
    if ver.status not in EDITABLE:
        raise Conflict(
            f"Cannot retire {_label(agent, ver)}: it is {ver.status.value}; only draft or testing "
            f"versions can be retired this way (published ones are deprecated through a transition)"
        )
    if not reason.strip():
        raise Invalid("A reason is required to retire an unreleased version")
    current = ver.status
    ver.status = AgentStatus.deprecated
    ver.deprecated_at = utcnow()
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_VERSION_TRANSITION,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={
            "agent": agent.name,
            "version": ver.version,
            "from_status": current.value,
            "to_status": AgentStatus.deprecated.value,
            "reason": reason,
        },
        output={"version": ver.version, "status": ver.status.value},
    )
    return ver


def add_provenance(
    session: Session,
    agent: Agent,
    version: int,
    extra: dict[str, Any],
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> AgentVersion:
    """Add keys to a version's provenance while it is draft or testing. Existing keys are never
    changed, and the test result is kept (provenance is not part of what was tested)."""
    ver = get_version(session, agent, version)
    if ver.status not in EDITABLE:
        raise Conflict(
            f"Cannot add provenance to {_label(agent, ver)}: it is {ver.status.value}; "
            f"provenance can only be added while draft or testing"
        )
    if not extra:
        raise Invalid("Nothing to add to the provenance")
    taken = sorted(set(extra) & set(ver.provenance))
    if taken:
        raise Conflict(
            f"Provenance of {_label(agent, ver)} already has {', '.join(taken)}; keys are add-only"
        )
    ver.provenance = {**ver.provenance, **extra}
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_VERSION_PROVENANCE_ADDED,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={"agent": agent.name, "version": ver.version, "keys": sorted(extra)},
        output={"added": extra},
    )
    return ver


# ------------------------------------------------------ embeddings/search


def reembed(
    session: Session,
    agent: Agent,
    version: int,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> AgentVersion:
    ver = get_version(session, agent, version)
    vec = embedding_service.embed_text(embedding_service.manifest_to_text(ver.manifest))
    if vec is None:
        raise Unavailable(
            "Could not compute the embedding: the Ollama embedding service is unreachable "
            "or returned an invalid response. Check that Ollama is running and the embedding "
            "model is pulled, then retry"
        )
    ver.manifest_embedding = vec
    session.flush()
    audit_service.record(
        session,
        ev.AGENT_VERSION_REEMBEDDED,
        actor,
        run_id=run_id,
        subject_type="agent_version",
        subject_id=str(ver.id),
        inputs={"agent": agent.name, "version": ver.version},
        output={"has_embedding": True, "dimensions": len(vec)},
    )
    return ver


def search(
    session: Session, query: str, k: int = 3, *, latest_only: bool = False
) -> list[tuple[AgentVersion, Agent, float]]:
    """Published agent versions ranked by cosine similarity (score = 1 - distance).

    With `latest_only`, an agent appears once, as its highest published version."""
    vec = embedding_service.embed_text(query)
    if vec is None:
        raise Unavailable(
            "Could not embed the search query: the Ollama embedding service is unreachable "
            "or returned an invalid response. Check that Ollama is running and the embedding "
            "model is pulled, then retry"
        )
    distance = AgentVersion.manifest_embedding.cosine_distance(vec)
    q = (
        select(AgentVersion, Agent, distance.label("distance"))
        .join(Agent, Agent.id == AgentVersion.agent_id)
        .where(
            AgentVersion.status == AgentStatus.published,
            AgentVersion.manifest_embedding.is_not(None),
        )
        .order_by(distance)
        .limit(k)
    )
    if latest_only:
        other = aliased(AgentVersion)
        q = q.where(
            AgentVersion.version
            == select(func.max(other.version))
            .where(other.agent_id == AgentVersion.agent_id, other.status == AgentStatus.published)
            .scalar_subquery()
        )
    rows = session.execute(q).all()
    return [(ver, agent, 1.0 - float(dist)) for ver, agent, dist in rows]
