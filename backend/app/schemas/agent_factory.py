"""Agent Factory: the request API, what the factory models write (judge verdict, agent draft) and
the response."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.plans import Filled

OutputType = Literal["number", "integer", "string", "boolean", "object", "list"]
BindingKind = Literal["skill", "tool", "mcp_server"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------- request API


class GapSpec(_Strict):
    """A capability gap, as the planner reports it."""

    capability: Filled
    required_inputs: list[Filled] = Field(default_factory=list)
    required_outputs: list[Filled] = Field(min_length=1)
    tools_needed: list[Filled] = Field(default_factory=list)
    reason: Filled


class FactoryRequestIn(_Strict):
    plan_id: uuid.UUID | None = None
    gap_id: str | None = Field(default=None, min_length=1, max_length=64)
    gap: GapSpec | None = None

    @model_validator(mode="after")
    def _one_source(self) -> "FactoryRequestIn":
        from_plan = self.plan_id is not None or self.gap_id is not None
        if from_plan and self.gap is not None:
            raise ValueError("give either 'plan_id' with 'gap_id', or 'gap', not both")
        if from_plan and (self.plan_id is None or self.gap_id is None):
            raise ValueError("'plan_id' and 'gap_id' go together")
        if not from_plan and self.gap is None:
            raise ValueError("give 'plan_id' with 'gap_id', or 'gap'")
        return self


class ApproveIn(_Strict):
    approved_by: Filled
    note: str = Field(default="", max_length=2000)


class RejectIn(_Strict):
    rejected_by: Filled
    reason: Filled


# ------------------------------------------------------------ what the models write


class JudgeVerdict(_Strict):
    reasoning: Filled
    duplicate: bool
    agent_name: str | None


class DraftIO(_Strict):
    name: Filled
    type: OutputType
    description: Filled


NO_TOOLS = (
    "Always an empty list: agents made by the factory deliver parameter specifications only and use "
    "no tools. Name any tool the agent would need in missing_tools instead."
)


class DraftManifest(_Strict):
    summary: Filled
    inputs: list[DraftIO]
    outputs: list[DraftIO]
    tools: list[Filled] = Field(description=NO_TOOLS)
    skills: list[Filled]
    tags: list[Filled]


class DraftBinding(_Strict):
    kind: BindingKind = Field(description="skill: factory agents are never bound to an MCP server or a tool")
    name: Filled
    version: int


class MissingTool(_Strict):
    """A tool the agent would need that the registry does not have: a follow-up, kept in provenance."""

    name: Filled
    why: Filled


class TestCase(_Strict):
    inputs: dict[str, Any]


class FactoryDraft(_Strict):
    # Field order is the order the model writes in: the analysis first.
    reasoning: Filled
    requires_new_tool: bool
    missing_tools: list[MissingTool]
    name: Filled
    description: Filled
    manifest: DraftManifest
    bindings: list[DraftBinding]
    instructions_markdown: Filled
    test_case: TestCase


# --------------------------------------------------------------------- response


class FactoryRequestOut(BaseModel):
    id: uuid.UUID
    status: str
    message: str
    warnings: list[str]
    plan_id: uuid.UUID | None
    gap_id: str | None
    gap_spec: dict[str, Any]
    agent_id: uuid.UUID | None
    agent_name: str | None
    agent_version: int | None
    duplicate_check: dict[str, Any] | None
    provenance: dict[str, Any] | None
    decision: dict[str, Any] | None
    error: str | None
    run_id: uuid.UUID
    created_by: str | None
    created_at: datetime
    updated_at: datetime
