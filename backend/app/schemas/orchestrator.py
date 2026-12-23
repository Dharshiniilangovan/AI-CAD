from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RunStatusName = Literal[
    "pending", "planning", "executing", "validating", "succeeded", "succeeded_with_flags",
    "failed_validation", "blocked", "failed",
]  # fmt: skip


class OrchestratorRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=4000)
    design_id: uuid.UUID | None = None
    design_version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("prompt")
    @classmethod
    def _filled(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value.strip()

    @model_validator(mode="after")
    def _version_needs_design(self) -> "OrchestratorRunIn":
        if self.design_version is not None and self.design_id is None:
            raise ValueError("'design_version' needs a 'design_id'")
        return self


class StepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    step_id: str
    group_index: int
    position: int
    depends_on: list[str]
    purpose: str
    agent_name: str
    agent_version: int
    kind: str | None
    tool_name: str | None
    status: str
    reused_from_step_id: uuid.UUID | None
    output: dict[str, Any] | None
    spec_changes: list[Any] | None
    tool_result: dict[str, Any] | None
    warnings: list[dict[str, Any]]
    error: str | None
    llm_attempts: int | None
    llm_latency_ms: int | None
    tool_latency_ms: int | None
    started_at: datetime | None
    finished_at: datetime | None


class OrchestratorRunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: uuid.UUID
    status: RunStatusName
    prompt: str
    plan_id: uuid.UUID | None
    design_id: uuid.UUID | None
    design_version: int | None
    validation_run_id: uuid.UUID | None
    error: str | None
    resumed_from_run_id: uuid.UUID | None
    created_by: str
    created_at: datetime
    finished_at: datetime | None


class OrchestratorRunOut(BaseModel):
    run_id: uuid.UUID
    status: RunStatusName
    run_status: str
    message: str | None = None
    prompt: str
    idempotency_key: str | None
    base_design_id: uuid.UUID | None
    base_version: int | None
    plan: dict[str, Any] | None
    steps: list[StepOut]
    spec_changes: list[Any] | None
    design_id: uuid.UUID | None
    design_version: int | None
    artifacts: list[dict[str, Any]]
    validation_run_id: uuid.UUID | None
    outcome: dict[str, Any] | None
    error: str | None
    current_step_id: str | None
    resumed_from_run_id: uuid.UUID | None
    resumed_as_run_id: uuid.UUID | None
    created_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    trace: str
