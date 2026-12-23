"""Idempotent seed data: reference skills, the CAD MCP server entry, six reference agents and the
prompts of the planner and the agent factory.

Run with `python -m app.seed`. Uses the same service layer as the REST API, so the same
rules apply (e.g. agents are only published after a passing test result and with published
bindings).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.actor import Actor
from app.db import get_session_factory
from app.models.agent import Agent, AgentVersion
from app.models.enums import AgentStatus, DocKind, ItemKind, ModelTier
from app.models.registry import RegistryItemVersion
from app.schemas.agents import Binding, IOField, Manifest
from app.services import agent_service, markdown_service, registry_service
from app.services.errors import ServiceError, Unavailable
from app.services.agent_factory_service import FACTORY_PROMPT_DOC, JUDGE_PROMPT_DOC
from app.services.planner_service import PROMPT_DOC

logger = logging.getLogger(__name__)

SEED_ACTOR = Actor.system("seed")
SEED_PROVENANCE = {"origin": "seed"}
SEED_TEST_NOTE = "seed data, no real test yet"
SEED_UPGRADE_NOTE = "seed upgrade of a seeded manifest, no real test yet"
SEED_PROMPT_UPGRADE_NOTE = "seed upgrade of seeded instructions, no real test yet"
SEED_DOC_UPGRADE_NOTE = "seed upgrade of a seeded orchestration prompt"

# ------------------------------------------------------------ registry items

SKILLS: list[tuple[str, str, str]] = [
    (
        "parametric_cad_basics",
        "How to build parametric CAD models with CadQuery-style operations.",
        """\
# Parametric CAD basics
- Express every dimension as a named parameter in millimetres; never hardcode magic numbers.
- Sketch on a workplane, then extrude, revolve or loft; keep one feature per operation.
- Build symmetric parts as a half profile revolved around the axis.
- Apply fillets and chamfers last, after all booleans, to avoid topology failures.
- Check every solid is valid and closed before exporting.
- Report the final value of each parameter alongside the exported geometry.
- Export STEP for exchange and IGES only when explicitly requested.
""",
    ),
    (
        "dfm_rules_of_thumb",
        "Design-for-manufacturing rules of thumb for injection-moulded housings.",
        """\
# DFM rules of thumb (injection moulding)
- Keep wall thickness uniform; ramp transitions instead of stepping.
- Never go below the minimum wall thickness defined in the rules file.
- Add draft to every face parallel to the pull direction (at least the configured minimum).
- Avoid undercuts; if unavoidable, flag them for side actions or redesign.
- Round internal corners (radius >= 0.5 x wall) to reduce stress and flow problems.
- Support bosses with ribs at ~60% of the wall thickness to avoid sink marks.
- Always cite the rule name and the measured value when reporting a violation.
""",
    ),
]

MCP_SERVER = (
    "cad_mcp",
    "CadQuery-based CAD MCP server (registry entry only; the server itself is built later).",
    {
        "transport": "streamable-http",
        "url": "http://cad-mcp:8001/mcp",
        "command": None,
        "declared_tools": [
            "build_handle",
            "build_head_coupling",
            "build_cavity",
            "build_seal_groove",
            "export_step_iges",
        ],
    },
)

# ------------------------------------------------------------------- agents


def _io(*items: tuple[str, str, str]) -> list[IOField]:
    return [IOField(name=n, type=t, description=d) for n, t, d in items]


AGENT_PROMPTS_DIR = Path(__file__).parent / "prompts" / "agents"


@dataclass
class AgentSeed:
    name: str
    description: str
    manifest: Manifest
    bindings: list[Binding] = field(default_factory=list)
    # Manifests that earlier releases of this seed published. A database whose newest version still
    # carries one of them unchanged gets a new version with `manifest` (see _upgrade_agent).
    previous_manifests: list[Manifest] = field(default_factory=list)
    # Instructions that earlier releases pinned. A newest version that still carries one of them,
    # unedited, gets a new version with the current instructions (see _upgrade_instructions).
    previous_prompts: list[str] = field(default_factory=list)

    @property
    def prompt(self) -> str:
        """The current instructions: backend/app/prompts/agents/<name>.md."""
        return (AGENT_PROMPTS_DIR / f"{self.name}.md").read_text(encoding="utf-8")


# What the first release seeded for the handle agent. It left out the shell's wall thickness and draft
# angle, which build_handle takes, so the planner sent wall-thickness changes to the DFM checker.
HANDLE_MANIFEST_V1 = Manifest(
    summary=(
        "Designs and sizes the electric toothbrush handle for ergonomic grip: handle "
        "length, grip diameter and hand comfort bounds."
    ),
    inputs=_io(
        ("handle_length_mm", "number", "Requested handle length"),
        ("grip_diameter_mm", "number", "Requested grip diameter"),
    ),
    outputs=_io(
        ("handle_geometry", "cad_ref", "Handle solid"),
        ("handle_parameters", "object", "Final length and diameter values"),
    ),
    tools=["build_handle"],
    skills=["parametric_cad_basics"],
    tags=["ergonomics", "handle", "grip", "cad"],
)


def _bindings(*skills: str) -> list[Binding]:
    return [Binding(kind=ItemKind.skill, name=s, version=1) for s in skills] + [
        Binding(kind=ItemKind.mcp_server, name="cad_mcp", version=1)
    ]


AGENTS: list[AgentSeed] = [
    AgentSeed(
        name="ergonomics_handle_agent",
        description="Designs the toothbrush handle for grip comfort within ergonomic bounds.",
        previous_prompts=["""\
# Ergonomics handle agent (placeholder prompt)
You design the handle of an electric toothbrush.
- Read the requested handle length and grip diameter from the design brief.
- Check them against the ergonomic bounds in the rules file (diameter and length ranges).
- Build the handle with the CAD MCP tool `build_handle` using millimetre parameters.
- If a requested value is out of bounds, clamp it and explain the change.
- Return the handle geometry reference and the final parameter values.
"""],
        manifest=Manifest(
            summary=(
                "Designs and sizes the electric toothbrush handle shell for ergonomic grip: handle "
                "length, grip diameter, wall thickness and draft angle, within hand comfort bounds."
            ),
            inputs=_io(
                ("handle_length_mm", "number", "Requested handle length"),
                ("grip_diameter_mm", "number", "Requested grip diameter"),
                ("wall_thickness_mm", "number", "Requested shell wall thickness"),
                ("draft_angle_deg", "number", "Requested draft angle of the shell"),
            ),
            outputs=_io(
                ("handle_geometry", "cad_ref", "Handle solid"),
                (
                    "handle_parameters",
                    "object",
                    "Final length, diameter, wall thickness and draft angle values",
                ),
            ),
            tools=["build_handle"],
            skills=["parametric_cad_basics"],
            tags=["ergonomics", "handle", "grip", "wall thickness", "cad"],
        ),
        bindings=_bindings("parametric_cad_basics"),
        previous_manifests=[HANDLE_MANIFEST_V1],
    ),
    AgentSeed(
        name="head_coupling_agent",
        description="Designs the brush-head coupling and its fit tolerances.",
        previous_prompts=["""\
# Head coupling agent (placeholder prompt)
You design the interface between the handle and the replaceable brush head.
- Read the shaft diameter and the head socket geometry from the design brief.
- Choose a coupling clearance inside the allowed clearance range in the rules file.
- Build the coupling with the CAD MCP tool `build_head_coupling`.
- Report the nominal dimensions, the clearance and the resulting fit tolerance.
- Flag couplings that would be too loose or too tight to snap-fit.
"""],
        manifest=Manifest(
            summary=(
                "Designs the brush-head coupling between handle and replaceable head: "
                "snap-fit interface, fit tolerance and clearance."
            ),
            inputs=_io(
                ("shaft_diameter_mm", "number", "Drive shaft diameter"),
                ("head_socket", "object", "Brush head socket geometry"),
            ),
            outputs=_io(
                ("coupling_geometry", "cad_ref", "Coupling solid"),
                ("fit_report", "object", "Clearance and tolerance values"),
            ),
            tools=["build_head_coupling"],
            skills=["parametric_cad_basics"],
            tags=["coupling", "brush head", "tolerance", "fit", "cad"],
        ),
        bindings=_bindings("parametric_cad_basics"),
    ),
    AgentSeed(
        name="motor_battery_cavity_agent",
        description="Sizes the internal cavity for the motor and battery with a safety margin.",
        previous_prompts=["""\
# Motor and battery cavity agent (placeholder prompt)
You size the internal cavity of the handle.
- Read the motor, battery and PCB envelope dimensions from the design brief.
- Compute the required cavity volume and add the configured minimum margin.
- Build the cavity with the CAD MCP tool `build_cavity`.
- Verify that every component envelope fits inside the cavity.
- Report cavity volume, component volume and the resulting margin percentage.
"""],
        manifest=Manifest(
            summary=(
                "Sizes the internal cavity for the motor, battery and electronics: cavity "
                "volume versus component envelope plus a safety margin."
            ),
            inputs=_io(
                ("component_envelopes", "list", "Motor, battery and PCB bounding envelopes"),
                ("handle_geometry", "cad_ref", "Handle solid to cut the cavity into"),
            ),
            outputs=_io(
                ("cavity_geometry", "cad_ref", "Cavity solid"),
                ("margin_report", "object", "Cavity volume, component volume, margin percent"),
            ),
            tools=["build_cavity"],
            skills=["parametric_cad_basics"],
            tags=["cavity", "motor", "battery", "volume", "margin", "packaging"],
        ),
        bindings=_bindings("parametric_cad_basics"),
    ),
    AgentSeed(
        name="seal_geometry_agent",
        description="Designs gasket grooves and seal geometry for waterproofing (IPX7).",
        previous_prompts=["""\
# Seal geometry agent (placeholder prompt)
You design the sealing features that keep water out of the handle (target IPX7).
- Read the joint locations and gasket (O-ring) cross-section from the design brief.
- Size the groove width and depth for the required gasket compression.
- Build the groove with the CAD MCP tool `build_seal_groove`.
- Check groove dimensions against the gasket stock and the moulding limits.
- Report groove dimensions, compression percentage and the IPX7 assumptions made.
"""],
        manifest=Manifest(
            summary=(
                "Designs the gasket groove and seal geometry for waterproofing, targeting "
                "IPX7 ingress protection: O-ring groove width, depth and compression."
            ),
            inputs=_io(
                ("joint_locations", "list", "Joints that must be sealed"),
                ("gasket_cross_section_mm", "number", "O-ring or gasket cross-section"),
            ),
            outputs=_io(
                ("seal_groove_geometry", "cad_ref", "Gasket groove solid"),
                ("seal_report", "object", "Groove dimensions and compression"),
            ),
            tools=["build_seal_groove"],
            skills=["parametric_cad_basics"],
            tags=["seal", "gasket", "o-ring", "waterproofing", "ipx7", "groove"],
        ),
        bindings=_bindings("parametric_cad_basics"),
    ),
    AgentSeed(
        name="dfm_agent",
        description="Checks a design for manufacturability (wall thickness, draft, undercuts).",
        previous_prompts=["""\
# DFM agent (placeholder prompt)
You review a design for injection-moulding manufacturability.
- Measure the minimum wall thickness and compare it with the rules file.
- Measure the draft angle of every face parallel to the pull direction.
- Detect undercuts that would block mould release.
- Report each violation with the rule name, the measured value and the limit.
- Suggest the smallest geometric change that resolves each violation.
"""],
        manifest=Manifest(
            summary=(
                "Checks design for manufacturability: wall thickness, draft angles and "
                "undercuts for injection moulding, reporting violations with measured values."
            ),
            inputs=_io(("design_geometry", "cad_ref", "Solid to analyse")),
            outputs=_io(
                ("dfm_findings", "list", "Violations with rule name, measured value, limit"),
            ),
            tools=["export_step_iges"],
            skills=["parametric_cad_basics", "dfm_rules_of_thumb"],
            tags=["dfm", "manufacturability", "wall thickness", "draft angle", "undercut"],
        ),
        bindings=_bindings("parametric_cad_basics", "dfm_rules_of_thumb"),
    ),
    AgentSeed(
        name="validation_agent",
        description="Runs staged design validation gates and reports rule and measured value.",
        previous_prompts=["""\
# Validation agent (placeholder prompt)
You run the staged validation gates on a finished design.
- Load every rule from the rules file; each gate maps to one or more rules.
- Run the gates in order and stop at the first blocking failure.
- For every gate, record the rule name, the measured value and pass or fail.
- Never modify the design; only report.
- Return an overall verdict plus the per-gate results.
"""],
        manifest=Manifest(
            summary=(
                "Runs the staged design validation gates against the configured rules and "
                "reports, for each gate, the rule and the measured value with pass or fail."
            ),
            inputs=_io(
                ("design_geometry", "cad_ref", "Finished design to validate"),
                ("rules", "object", "Rule set to validate against"),
            ),
            outputs=_io(
                ("validation_report", "object", "Per-gate rule, measured value and verdict"),
            ),
            tools=["export_step_iges"],
            skills=["dfm_rules_of_thumb"],
            tags=["validation", "gates", "rules", "verification", "report"],
        ),
        bindings=_bindings("dfm_rules_of_thumb"),
    ),
]

# First versions of the orchestration prompts. Later versions are made through the context API.
PROMPTS_DIR = Path(__file__).parent / "prompts"
PLANNER_PROMPT_FILE = PROMPTS_DIR / "planner_system_prompt.md"
ORCHESTRATION_DOCS: list[tuple[str, Path]] = [
    (PROMPT_DOC, PLANNER_PROMPT_FILE),
    (FACTORY_PROMPT_DOC, PROMPTS_DIR / f"{FACTORY_PROMPT_DOC}.md"),
    (JUDGE_PROMPT_DOC, PROMPTS_DIR / f"{JUDGE_PROMPT_DOC}.md"),
]
# Texts an earlier release seeded as the latest version of an orchestration prompt, kept verbatim.
# A doc still at one of them, untouched, is moved to the current file by the seed (see below).
PREVIOUS_PROMPTS_DIR = PROMPTS_DIR / "previous"
PREVIOUS_ORCHESTRATION_PROMPTS: dict[str, list[Path]] = {
    FACTORY_PROMPT_DOC: [PREVIOUS_PROMPTS_DIR / f"{FACTORY_PROMPT_DOC}.v1.md"],
}


# ------------------------------------------------------------------- runner


@dataclass
class SeedReport:
    created: dict[str, list[str]] = field(default_factory=lambda: {"items": [], "agents": [], "docs": []})
    embeddings_filled: list[str] = field(default_factory=list)
    upgraded: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return any(self.created.values()) or bool(self.embeddings_filled) or bool(self.upgraded)


def _seed_item(
    session: Session, kind: ItemKind, name: str, description: str, spec: dict[str, Any]
) -> bool:
    item = registry_service.find_item(session, kind, name)
    created = False
    if item is None:
        item = registry_service.create_item(session, kind, name, description, actor=SEED_ACTOR)
        created = True
    has_versions = session.scalar(
        select(RegistryItemVersion.id).where(RegistryItemVersion.item_id == item.id).limit(1)
    )
    if has_versions is None:
        registry_service.add_version(session, item, spec, "seed data", actor=SEED_ACTOR)
        registry_service.publish(session, item, 1, actor=SEED_ACTOR)
        created = True
    return created


def _seed_agent(session: Session, seed: AgentSeed, report: SeedReport) -> None:
    agent = agent_service.find_agent(session, seed.name)
    if agent is None:
        agent = agent_service.create_agent(session, seed.name, seed.description, actor=SEED_ACTOR)
    versions = agent_service.list_versions(session, agent)
    if not versions:
        ver = agent_service.create_version(
            session,
            agent,
            seed.prompt,
            seed.manifest,
            seed.bindings,
            ModelTier.worker,
            dict(SEED_PROVENANCE),
            actor=SEED_ACTOR,
        )
        agent_service.record_test_result(
            session, agent, ver.version, True, SEED_TEST_NOTE, actor=SEED_ACTOR
        )
        agent_service.transition(
            session, agent, ver.version, AgentStatus.testing, actor=SEED_ACTOR
        )
        agent_service.transition(
            session, agent, ver.version, AgentStatus.published, actor=SEED_ACTOR
        )
        report.created["agents"].append(seed.name)
        return
    if _upgrade_agent(session, agent, seed, versions[-1], report):
        return
    if _upgrade_instructions(session, agent, seed, versions[-1], report):
        return
    # Already seeded: only fill in an embedding that was missing (e.g. Ollama was down).
    for ver in versions:
        if ver.provenance.get("origin") == "seed" and ver.manifest_embedding is None:
            try:
                agent_service.reembed(session, agent, ver.version, actor=SEED_ACTOR)
                report.embeddings_filled.append(f"{seed.name} v{ver.version}")
            except ServiceError as exc:
                logger.warning("Could not embed %s v%s: %s", seed.name, ver.version, exc)


def _upgrade_agent(
    session: Session, agent: Agent, seed: AgentSeed, newest: AgentVersion, report: SeedReport
) -> bool:
    """Bring an agent seeded by an earlier release up to `seed.manifest`, through the normal
    lifecycle: new version, test result, testing, published (which needs the test result and
    published bindings), then the superseded version is deprecated.

    Only when nobody has touched it: its newest version is the published seed version and still
    carries a manifest an earlier seed published. Any other state (an edited manifest, a newer draft,
    a deprecated agent) is left alone. If the new version cannot be embedded, nothing is changed and
    the next seed run tries again."""
    if (
        newest.status != AgentStatus.published
        or newest.provenance.get("origin") != "seed"
        or not seed.previous_manifests
    ):
        return False
    published = Manifest.model_validate(newest.manifest)
    if published == seed.manifest or published not in seed.previous_manifests:
        return False
    label = f"{seed.name} v{newest.version}"
    try:
        with session.begin_nested():
            ver = agent_service.create_version(
                session,
                agent,
                seed.prompt,
                seed.manifest,
                seed.bindings,
                newest.model_tier,
                {**SEED_PROVENANCE, "upgrade_of": newest.version},
                actor=SEED_ACTOR,
            )
            if not ver.has_embedding:
                raise Unavailable("the embedding service did not answer")
            agent_service.record_test_result(
                session, agent, ver.version, True, SEED_UPGRADE_NOTE, actor=SEED_ACTOR
            )
            for status in (AgentStatus.testing, AgentStatus.published):
                agent_service.transition(session, agent, ver.version, status, actor=SEED_ACTOR)
            agent_service.transition(
                session, agent, newest.version, AgentStatus.deprecated, actor=SEED_ACTOR
            )
    except ServiceError as exc:
        logger.warning("Could not upgrade %s, left as it was: %s", label, exc)
        return False
    report.upgraded.append(f"{label} -> v{ver.version}")
    return True


def _upgrade_instructions(
    session: Session, agent: Agent, seed: AgentSeed, newest: AgentVersion, report: SeedReport
) -> bool:
    """Replace instructions an earlier release seeded with the current ones, through the normal
    lifecycle (new version with the same manifest and bindings, test result, testing, published,
    the superseded version deprecated), the same way manifest upgrades go.

    Only when nobody has touched it: its newest version is the published seed version with the
    current seed manifest, it pins instructions an earlier seed shipped, and nobody has added a
    later version to its prompt document."""
    if (
        newest.status != AgentStatus.published
        or newest.provenance.get("origin") != "seed"
        or not seed.previous_prompts
        or Manifest.model_validate(newest.manifest) != seed.manifest
    ):
        return False
    doc = markdown_service.get_doc(session, newest.prompt_doc_id)
    pinned = markdown_service.get_version(session, doc, newest.prompt_version)
    latest = markdown_service.latest_version(session, doc)
    if (
        pinned.content == seed.prompt
        or pinned.content not in seed.previous_prompts
        or latest is None
        or latest.version != newest.prompt_version
    ):
        return False
    label = f"{seed.name} v{newest.version}"
    try:
        with session.begin_nested():
            ver = agent_service.create_version(
                session,
                agent,
                seed.prompt,
                seed.manifest,
                [Binding.model_validate(b) for b in newest.bindings],
                newest.model_tier,
                {**SEED_PROVENANCE, "upgrade_of": newest.version, "upgrade": "instructions"},
                actor=SEED_ACTOR,
            )
            if not ver.has_embedding:
                raise Unavailable("the embedding service did not answer")
            agent_service.record_test_result(
                session, agent, ver.version, True, SEED_PROMPT_UPGRADE_NOTE, actor=SEED_ACTOR
            )
            for status in (AgentStatus.testing, AgentStatus.published):
                agent_service.transition(session, agent, ver.version, status, actor=SEED_ACTOR)
            agent_service.transition(
                session, agent, newest.version, AgentStatus.deprecated, actor=SEED_ACTOR
            )
    except ServiceError as exc:
        logger.warning("Could not upgrade the instructions of %s, left as they were: %s", label, exc)
        return False
    report.upgraded.append(f"{label} -> v{ver.version} (instructions)")
    return True


def _seed_orchestration_doc(session: Session, name: str, path: Path) -> bool:
    """Create the prompt doc if it has no version yet. Existing versions are never touched."""
    doc = markdown_service.get_doc_by_name(session, name)
    if doc is None:
        doc = markdown_service.create_doc(session, name, DocKind.orchestration, actor=SEED_ACTOR)
    if markdown_service.latest_version(session, doc) is not None:
        return False
    content = path.read_text(encoding="utf-8")
    markdown_service.add_version(session, doc, content, "seed data", "seed", actor=SEED_ACTOR)
    return True


def _upgrade_orchestration_doc(session: Session, name: str, path: Path, report: SeedReport) -> bool:
    """Add the current seed text as a new active version of a prompt an earlier release seeded, the
    same way any doc version is made (audited doc.version.created; history kept, rollback works).

    Only when nobody has touched it: its latest version is the active one and holds, verbatim, a
    text an earlier seed shipped. An edited or rolled-back doc is left as it is."""
    previous = [p.read_text(encoding="utf-8") for p in PREVIOUS_ORCHESTRATION_PROMPTS.get(name, [])]
    doc = markdown_service.get_doc_by_name(session, name)
    if doc is None or not previous:
        return False
    latest = markdown_service.latest_version(session, doc)
    current = path.read_text(encoding="utf-8")
    if (
        latest is None
        or doc.active_version != latest.version
        or latest.content == current
        or latest.content not in previous
    ):
        return False
    ver = markdown_service.add_version(
        session, doc, current, SEED_DOC_UPGRADE_NOTE, "seed", actor=SEED_ACTOR
    )
    report.upgraded.append(f"{name} v{latest.version} -> v{ver.version} (prompt)")
    return True


def run_seed(session: Session) -> SeedReport:
    report = SeedReport()
    for name, description, instructions in SKILLS:
        if _seed_item(
            session, ItemKind.skill, name, description, {"instructions_md": instructions}
        ):
            report.created["items"].append(f"skill:{name}")
    name, description, spec = MCP_SERVER
    if _seed_item(session, ItemKind.mcp_server, name, description, spec):
        report.created["items"].append(f"mcp_server:{name}")
    for agent_seed in AGENTS:
        _seed_agent(session, agent_seed, report)
    for doc_name, path in ORCHESTRATION_DOCS:
        if _seed_orchestration_doc(session, doc_name, path):
            report.created["docs"].append(doc_name)
        else:
            _upgrade_orchestration_doc(session, doc_name, path, report)
    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with get_session_factory()() as session:
        report = run_seed(session)
        session.commit()
        n_agents = len(agent_service.list_agents(session, AgentStatus.published))
    if report.changed:
        print(f"created items:  {report.created['items'] or '-'}")
        print(f"created agents: {report.created['agents'] or '-'}")
        print(f"created docs:   {report.created['docs'] or '-'}")
        if report.embeddings_filled:
            print(f"embeddings filled: {report.embeddings_filled}")
        if report.upgraded:
            print(f"upgraded: {report.upgraded}")
    else:
        print("seed data already present; nothing changed")
    print(f"published agents now: {n_agents}")


if __name__ == "__main__":
    main()
