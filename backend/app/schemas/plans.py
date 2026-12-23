"""The planner's output (`PlanDraft`, what the model writes) and the stored plan (`PlanDocument`)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.audit.hashing import clean_text

PROMPT_MAX_CHARS = 4000

PlanStatus = Literal["ready", "needs_agents"]
GapVerdict = Literal["confirmed", "likely_covered"]


def _filled(value: str) -> str:
    value = clean_text(value).strip()
    if not value:
        raise ValueError("must not be blank")
    return value


# A validator, not min_length: it stays out of the JSON schema that constrains the model.
Filled = Annotated[str, AfterValidator(_filled)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# -------------------------------------------------------- what the model writes


class Requirement(_Strict):
    need: Filled
    covered_by: Filled | None
    why: Filled


class PlanStep(_Strict):
    step_id: Filled
    agent_name: Filled
    agent_version: int
    purpose: Filled
    depends_on: list[Filled]
    reason: Filled


class SkippedAgent(_Strict):
    agent_name: Filled
    reason: Filled


class GapDraft(_Strict):
    capability: Filled
    required_inputs: list[Filled]
    required_outputs: list[Filled]
    tools_needed: list[Filled]
    reason: Filled


class PlanDraft(_Strict):
    # Field order is the order the model writes in: the analysis comes before the decisions.
    requirements: list[Requirement]
    steps: list[PlanStep]
    skipped_agents: list[SkippedAgent]
    gaps: list[GapDraft]
    notes: list[Annotated[str, AfterValidator(clean_text)]]


# ------------------------------------------------------------- what is stored


class PlanRequest(BaseModel):
    prompt: str
    design_id: uuid.UUID | None = None
    version: int | None = None


class DesignContext(BaseModel):
    """The existing design as the model saw it."""

    design_id: uuid.UUID
    version: int
    name: str
    source: Literal["graph", "postgres"]
    summary: list[str]


class ClosestAgent(BaseModel):
    agent_name: str
    similarity: float


class PlanGap(GapDraft):
    gap_id: str
    closest_existing: ClosestAgent | None
    verdict: GapVerdict


class PlanDocument(BaseModel):
    request: PlanRequest
    design_context: DesignContext | None
    status: PlanStatus
    requirements: list[Requirement]
    steps: list[PlanStep]
    parallel_groups: list[list[str]]
    skipped_agents: list[SkippedAgent]
    gaps: list[PlanGap]
    notes: list[str]
    requires_validation: Literal[True] = True


# ------------------------------------------------------------------------ API


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=PROMPT_MAX_CHARS),
        # First, so that text Postgres and JSON cannot carry never reaches either of them.
        BeforeValidator(lambda v: clean_text(v) if isinstance(v, str) else v),
    ]
    design_id: uuid.UUID | None = None
    version: int | None = Field(default=None, ge=1, le=2**31 - 1)

    @model_validator(mode="after")
    def _version_needs_design(self) -> "PlanIn":
        if self.version is not None and self.design_id is None:
            raise ValueError("'version' needs a 'design_id'")
        return self


class PlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: PlanStatus
    prompt: str
    design_id: uuid.UUID | None
    version: int | None
    plan: PlanDocument
    prompt_doc_version: int
    model: str
    attempts: int
    latency_ms: int
    run_id: uuid.UUID
    created_by: str | None
    created_at: datetime
