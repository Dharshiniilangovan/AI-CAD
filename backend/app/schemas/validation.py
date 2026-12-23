from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.rules import Rules

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RulesOut(BaseModel):
    rules: Rules
    sha256: str
    path: str


class RegressionOverrideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: NonEmpty
    approved_by: NonEmpty


class ValidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    halt_on_fail: bool = False
    regression_override: RegressionOverrideIn | None = None


class ValidationResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    gate: str
    gate_order: int
    rule: str
    description: str
    status: str
    measured_value: Any
    unit: str | None
    threshold: Any
    message: str
    details: dict[str, Any]
    audit_event_id: uuid.UUID
    created_at: datetime


class ValidationRunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    design_version_id: uuid.UUID
    design_id: uuid.UUID
    version: int
    overall_status: str
    halt_on_fail: bool
    halted_after_gate: str | None
    gates_not_run: list[str]
    baseline_version: int | None
    regression_override: dict[str, Any] | None
    rules_snapshot: dict[str, Any]
    rules_sha256: str
    run_id: uuid.UUID | None
    started_event_id: uuid.UUID
    created_by: str | None
    created_at: datetime


class ValidationRunOut(ValidationRunSummary):
    results: list[ValidationResultOut]


class CheckSpecIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]


class ViolationOut(BaseModel):
    rule: str
    spec_path: str
    value: Any
    limit: Any
    severity: str


class CheckSpecOut(BaseModel):
    ok: bool
    violations: list[ViolationOut]
