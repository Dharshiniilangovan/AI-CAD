"""Audit event type constants."""
from __future__ import annotations

RUN_CREATED = "run.created"
RUN_FINISHED = "run.finished"
LLM_CALL = "llm.call"

MARKDOWN_DOC_CREATED = "markdown.doc.created"
MARKDOWN_VERSION_ADDED = "markdown.version.added"
MARKDOWN_ROLLBACK = "markdown.rollback"

REGISTRY_ITEM_CREATED = "registry.item.created"
REGISTRY_VERSION_CREATED = "registry.version.created"
REGISTRY_VERSION_PATCHED = "registry.version.patched"
REGISTRY_VERSION_PUBLISHED = "registry.version.published"
REGISTRY_VERSION_DEPRECATED = "registry.version.deprecated"

AGENT_CREATED = "agent.created"
AGENT_VERSION_CREATED = "agent.version.created"
AGENT_VERSION_PATCHED = "agent.version.patched"
AGENT_VERSION_TEST_RESULT = "agent.version.test_result"
AGENT_VERSION_TRANSITION = "agent.version.transition"
AGENT_VERSION_REEMBEDDED = "agent.version.reembedded"
AGENT_VERSION_PROVENANCE_ADDED = "agent.version.provenance_added"

DESIGN_CREATED = "design.created"
DESIGN_VERSION_CREATED = "design.version.created"
ARTIFACT_REGISTERED = "artifact.registered"
# A viewer mesh (binary STL) was tessellated from a version's STEP file and cached in MinIO.
DESIGN_MESH_GENERATED = "design.mesh.generated"

GRAPH_DESIGN_BUILT = "graph.design.built"
GRAPH_BUILD_FAILED = "graph.build.failed"

VALIDATION_RUN_STARTED = "validation.run.started"
VALIDATION_RULE_EVALUATED = "validation.rule.evaluated"
VALIDATION_RUN_COMPLETED = "validation.run.completed"
GUARDRAIL_SPEC_CHECKED = "guardrail.spec.checked"

PLAN_REQUESTED = "planner.plan.requested"
PLAN_CANDIDATES = "planner.candidates.retrieved"
PLAN_CREATED = "planner.plan.created"
PLAN_FAILED = "planner.plan.failed"

FACTORY_REQUEST_CREATED = "factory.request.created"
FACTORY_DUPLICATE_CHECKED = "factory.duplicate.checked"
FACTORY_DRAFT_GENERATED = "factory.draft.generated"
FACTORY_TEST_COMPLETED = "factory.test.completed"
FACTORY_SIGNOFF_REQUESTED = "factory.signoff.requested"
FACTORY_AGENT_APPROVED = "factory.agent.approved"
FACTORY_AGENT_REJECTED = "factory.agent.rejected"
FACTORY_AGENT_AUTO_APPROVED = "factory.agent.auto_approved"
FACTORY_REQUEST_NEEDS_TOOL = "factory.request.needs_tool"
FACTORY_REQUEST_FAILED = "factory.request.failed"

# Runtime orchestrator (the run's own run.created / run.finished come from run_service)
RUN_PLANNING = "run.planning"
RUN_BLOCKED = "run.blocked"
RUN_STEP_STARTED = "run.step.started"
RUN_STEP_COMPLETED = "run.step.completed"
RUN_STEP_FAILED = "run.step.failed"
RUN_STEP_SKIPPED = "run.step.skipped"
MCP_TOOL_CALL = "mcp.tool.call"
RUN_VERSION_CREATED = "run.version.created"
RUN_VALIDATION_COMPLETED = "run.validation.completed"
RUN_GRAPH_UPDATED = "run.graph.updated"
RUN_COMPLETED = "run.completed"
RUN_INTERRUPTED = "run.interrupted"
RUN_RESUMED = "run.resumed"
