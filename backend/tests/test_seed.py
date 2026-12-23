from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import seed
from app.models.agent import Agent, AgentVersion
from app.models.enums import AgentStatus, ItemKind, ModelTier
from app.models.markdown import MarkdownDoc
from app.models.registry import RegistryItem, RegistryItemVersion
from app.services import agent_service, embedding_service

EXPECTED_AGENTS = {
    "ergonomics_handle_agent",
    "head_coupling_agent",
    "motor_battery_cavity_agent",
    "seal_geometry_agent",
    "dfm_agent",
    "validation_agent",
}


def _count(session: Session, model) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_seed_creates_expected_data(session: Session) -> None:
    report = seed.run_seed(session)
    assert report.changed
    assert {a.name for a in session.scalars(select(Agent))} == EXPECTED_AGENTS
    skills = {i.name for i in session.scalars(select(RegistryItem).where(RegistryItem.kind == ItemKind.skill))}
    assert skills == {"parametric_cad_basics", "dfm_rules_of_thumb"}
    mcp = session.scalars(select(RegistryItem).where(RegistryItem.kind == ItemKind.mcp_server)).one()
    assert mcp.name == "cad_mcp"
    assert all(v.status.value == "published" for v in session.scalars(select(RegistryItemVersion)))

    for ver in session.scalars(select(AgentVersion)):
        assert ver.status == AgentStatus.published and ver.model_tier == ModelTier.worker
        assert ver.provenance == {"origin": "seed"}
        assert ver.test_result["passed"] is True
        assert ver.test_result["notes"] == "seed data, no real test yet"
        assert ver.has_embedding
        assert ver.manifest["summary"] and ver.manifest["inputs"] and ver.manifest["outputs"]
        assert ver.manifest["tools"] and ver.manifest["skills"] and ver.manifest["tags"]
        assert {b["kind"] for b in ver.bindings} >= {"mcp_server", "skill"}
    assert _count(session, MarkdownDoc) == 9  # six agent prompts, the planner's, the factory's two


def test_seed_prompts_state_their_contract(session: Session) -> None:
    """Agent instructions (rewritten for execution) name every reply key and the units; the
    placeholder versions they replace stay recognisable for the upgrade."""
    for a in seed.AGENTS:
        lines = [l for l in a.prompt.splitlines() if l.strip()]
        assert 10 <= len(lines) <= 60, a.name
        assert a.name in a.prompt and "mm" in a.prompt and a.previous_prompts, a.name
        for o in a.manifest.outputs:
            if o.type != "cad_ref":
                assert f"`{o.name}`" in a.prompt, (a.name, o.name)
        if any(t != "export_step_iges" for t in a.manifest.tools):
            assert "`tool_arguments`" in a.prompt and "never clamp" in a.prompt.lower(), a.name
    for _, _, md in seed.SKILLS:
        assert 5 <= len([l for l in md.splitlines() if l.strip()]) <= 10


def test_seed_is_idempotent(session: Session) -> None:
    seed.run_seed(session)
    snapshot = (
        _count(session, Agent),
        _count(session, AgentVersion),
        _count(session, RegistryItem),
        _count(session, RegistryItemVersion),
        _count(session, MarkdownDoc),
    )
    assert snapshot[:3] == (6, 6, 3)
    report = seed.run_seed(session)
    assert not report.changed
    again = (
        _count(session, Agent),
        _count(session, AgentVersion),
        _count(session, RegistryItem),
        _count(session, RegistryItemVersion),
        _count(session, MarkdownDoc),
    )
    assert again == snapshot


def test_seed_rerun_fills_embeddings_missing_from_first_run(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import fake_embed

    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    seed.run_seed(session)
    assert all(not v.has_embedding for v in session.scalars(select(AgentVersion)))

    monkeypatch.setattr(embedding_service, "embed_text", fake_embed)
    report = seed.run_seed(session)
    assert len(report.embeddings_filled) == 6
    assert _count(session, Agent) == 6 and _count(session, AgentVersion) == 6
    assert all(v.has_embedding for v in session.scalars(select(AgentVersion)))


def test_seed_agents_are_distinguishable_by_search(session: Session) -> None:
    seed.run_seed(session)
    top = lambda q: agent_service.search(session, q, k=1)[0][1].name  # noqa: E731
    assert top("check wall thickness and draft angles") == "dfm_agent"
    assert top("gasket groove for waterproofing") == "seal_geometry_agent"


def test_seeded_agents_listed_via_api(client: TestClient, session: Session) -> None:
    seed.run_seed(session)
    r = client.get("/api/v1/agents", params={"status": "published"})
    assert r.status_code == 200
    assert {a["name"] for a in r.json()} == EXPECTED_AGENTS


# ------------------------------------------- the handle agent's corrected manifest

HANDLE = "ergonomics_handle_agent"


def _handle_seed() -> seed.AgentSeed:
    return next(a for a in seed.AGENTS if a.name == HANDLE)


def _seed_first_release(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed the way the first release did: the handle agent with its original manifest."""
    import dataclasses

    old = [
        dataclasses.replace(a, manifest=seed.HANDLE_MANIFEST_V1, previous_manifests=[])
        if a.name == HANDLE
        else a
        for a in seed.AGENTS
    ]
    with monkeypatch.context() as m:
        m.setattr(seed, "AGENTS", old)
        seed.run_seed(session)


def _versions(session: Session, name: str) -> list[AgentVersion]:
    return agent_service.list_versions(session, agent_service.find_agent(session, name))


def _snapshot(session: Session) -> dict[str, list[tuple[int, str, dict]]]:
    return {
        a.name: [(v.version, v.status.value, v.manifest) for v in _versions(session, a.name)]
        for a in seed.AGENTS
    }


def test_handle_manifest_declares_the_shell_inputs_build_handle_takes(session: Session) -> None:
    seed.run_seed(session)
    (ver,) = _versions(session, HANDLE)
    names = [f["name"] for f in ver.manifest["inputs"]]
    assert names == ["handle_length_mm", "grip_diameter_mm", "wall_thickness_mm", "draft_angle_deg"]
    summary = ver.manifest["summary"]
    assert "wall thickness" in summary and "draft angle" in summary
    assert ver.manifest["tools"] == ["build_handle"] and seed.HANDLE_MANIFEST_V1 in _handle_seed().previous_manifests
    # Only the handle agent remembers an earlier manifest.
    assert [a.name for a in seed.AGENTS if a.previous_manifests] == [HANDLE]


def test_existing_database_is_upgraded_through_the_registry_lifecycle(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.audit import events as ev
    from app.services import audit_service
    from tests.conftest import fake_embed

    _seed_first_release(session, monkeypatch)
    before = _snapshot(session)
    (v1,) = _versions(session, HANDLE)
    seq = audit_service.list_events(session, limit=1000)[-1].seq

    report = seed.run_seed(session)
    assert report.upgraded == [f"{HANDLE} v1 -> v2"] and report.changed
    assert not report.created["agents"] and not report.embeddings_filled
    old, new = _versions(session, HANDLE)
    assert (old.version, old.status, old.manifest) == (1, AgentStatus.deprecated, v1.manifest)
    assert old.deprecated_at is not None
    assert new.status == AgentStatus.published and new.published_at is not None
    assert new.manifest == _handle_seed().manifest.model_dump(mode="json")
    assert new.provenance == {"origin": "seed", "upgrade_of": 1}
    assert new.test_result["passed"] is True and new.test_result["notes"] == seed.SEED_UPGRADE_NOTE
    assert new.bindings == old.bindings and new.model_tier == old.model_tier
    # The prompt did not change, so both versions pin the same prompt version.
    assert (new.prompt_doc_id, new.prompt_version) == (old.prompt_doc_id, old.prompt_version)
    expected = fake_embed(embedding_service.manifest_to_text(_handle_seed().manifest))
    assert list(new.manifest_embedding) == pytest.approx(expected)
    # No other agent changed.
    after = _snapshot(session)
    assert {k: v for k, v in after.items() if k != HANDLE} == {k: v for k, v in before.items() if k != HANDLE}

    # Every step went through the audited registry services, in lifecycle order.
    steps = [
        (e.event_type, e.inputs.get("version"), e.inputs.get("to_status"))
        for e in audit_service.list_events(session, limit=1000)
        if e.seq > seq
    ]
    assert steps == [
        (ev.AGENT_VERSION_CREATED, None, None),
        (ev.AGENT_VERSION_TEST_RESULT, 2, None),
        (ev.AGENT_VERSION_TRANSITION, 2, "testing"),
        (ev.AGENT_VERSION_TRANSITION, 2, "published"),
        (ev.AGENT_VERSION_TRANSITION, 1, "deprecated"),
    ]
    assert audit_service.verify_chain(session)["ok"]

    # Search sees only the new version.
    hits = [(a.name, v.version) for v, a, _ in agent_service.search(session, "handle wall thickness", 10, latest_only=True)]
    assert (HANDLE, 2) in hits and (HANDLE, 1) not in hits

    # Seeding again changes nothing.
    assert not seed.run_seed(session).changed
    assert _snapshot(session) == after


def _publish(session: Session, name: str, manifest, origin: str = "human") -> AgentVersion:
    agent = agent_service.find_agent(session, name)
    s = _handle_seed()
    ver = agent_service.create_version(session, agent, s.prompt, manifest, s.bindings, provenance={"origin": origin})
    agent_service.record_test_result(session, agent, ver.version, True, "ok")
    agent_service.transition(session, agent, ver.version, AgentStatus.testing)
    agent_service.transition(session, agent, ver.version, AgentStatus.published)
    return ver


@pytest.mark.parametrize("change", ["published edit", "draft edit", "deprecated", "edited manifest"])
def test_seed_never_overwrites_what_a_user_changed(
    session: Session, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _seed_first_release(session, monkeypatch)
    agent = agent_service.find_agent(session, HANDLE)
    edited = seed.HANDLE_MANIFEST_V1.model_copy(update={"tags": ["ergonomics", "handle", "mine"]})
    if change == "published edit":  # the user's own manifest, published on top of the seed's
        _publish(session, HANDLE, edited)
    elif change == "draft edit":  # work in progress on top of the seeded version
        s = _handle_seed()
        agent_service.create_version(session, agent, s.prompt, edited, s.bindings)
    elif change == "deprecated":  # the user retired the agent
        agent_service.transition(session, agent, 1, AgentStatus.deprecated)
    else:  # published from a seed, but not with any manifest a seed ever shipped
        _publish(session, HANDLE, edited, origin="seed")
    before = _snapshot(session)
    report = seed.run_seed(session)
    assert report.upgraded == [] and _snapshot(session) == before


def test_upgrade_waits_for_the_embedding_service(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import audit_service
    from tests.conftest import fake_embed

    _seed_first_release(session, monkeypatch)
    before = _snapshot(session)
    events = len(audit_service.list_events(session, limit=1000))
    monkeypatch.setattr(embedding_service, "embed_text", lambda t: None)
    report = seed.run_seed(session)
    # Nothing half-done is left behind: no draft, no deprecation, no events.
    assert report.upgraded == [] and _snapshot(session) == before
    assert len(audit_service.list_events(session, limit=1000)) == events
    assert audit_service.verify_chain(session)["ok"]

    monkeypatch.setattr(embedding_service, "embed_text", fake_embed)
    assert seed.run_seed(session).upgraded == [f"{HANDLE} v1 -> v2"]


# ------------------------------------------------------- orchestration prompt upgrade


def _old_factory_doc(session: Session):
    """A database an earlier release seeded: the factory prompt doc at v1 = the previous text."""
    from app.services import markdown_service
    from app.services.agent_factory_service import FACTORY_PROMPT_DOC

    seed.run_seed(session)
    doc = session.scalars(select(MarkdownDoc).where(MarkdownDoc.name == FACTORY_PROMPT_DOC)).one()
    for v in markdown_service.list_versions(session, doc):
        session.delete(v)
    session.flush()
    doc.active_version = None
    (old,) = seed.PREVIOUS_ORCHESTRATION_PROMPTS[FACTORY_PROMPT_DOC]
    markdown_service.add_version(session, doc, old.read_text(encoding="utf-8"), "seed data", "seed")
    session.flush()
    return doc


def test_an_unedited_seeded_factory_prompt_gets_the_new_version_once(session: Session) -> None:
    from app.audit import events as ev
    from app.services import audit_service, markdown_service
    from app.services.agent_factory_service import FACTORY_PROMPT_DOC, _doc

    doc = _old_factory_doc(session)
    current = (seed.PROMPTS_DIR / f"{FACTORY_PROMPT_DOC}.md").read_text(encoding="utf-8")
    old = seed.PREVIOUS_ORCHESTRATION_PROMPTS[FACTORY_PROMPT_DOC][0].read_text(encoding="utf-8")
    assert old != current and "is NOT a reason for `requires_new_tool`" in current

    report = seed.run_seed(session)
    assert report.upgraded == [f"{FACTORY_PROMPT_DOC} v1 -> v2 (prompt)"]
    v1, v2 = markdown_service.list_versions(session, doc)
    assert (v1.content, v2.content, doc.active_version) == (old, current, 2)
    assert v2.message == seed.SEED_DOC_UPGRADE_NOTE and v2.author == "seed"
    assert _doc(session, FACTORY_PROMPT_DOC) == (current, 2)  # what the factory now drafts with
    created = audit_service.list_events(session, event_type=ev.MARKDOWN_VERSION_ADDED)[-1]
    assert created.actor_name == "seed" and created.subject_id == str(doc.id)
    assert not seed.run_seed(session).changed  # a second seed changes nothing


@pytest.mark.parametrize("how", ["edited", "rolled_back"])
def test_an_edited_or_rolled_back_factory_prompt_is_left_alone(session: Session, how: str) -> None:
    from app.services import markdown_service

    doc = _old_factory_doc(session)
    markdown_service.add_version(session, doc, "# my own factory prompt\n", "mine", "operator")
    if how == "rolled_back":
        # The user went back to the seeded v1: still not the seed's to change (active != latest).
        markdown_service.rollback(session, doc, 1, actor=seed.SEED_ACTOR)
    before = [(v.version, v.content_hash) for v in markdown_service.list_versions(session, doc)]
    assert seed.run_seed(session).upgraded == []
    assert [(v.version, v.content_hash) for v in markdown_service.list_versions(session, doc)] == before
