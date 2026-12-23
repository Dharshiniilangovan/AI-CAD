from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any

from app.rules import Rules

GEOMETRIC_VALIDITY = "geometric_validity"
DFM = "dfm"
ERGONOMICS = "ergonomics"
ASSEMBLY_FIT = "assembly_fit"
SEALING_IPX7 = "sealing_ipx7"
REGRESSION = "regression"

# The fixed order in which the gates run.
GATES = (GEOMETRIC_VALIDITY, DFM, ERGONOMICS, ASSEMBLY_FIT, SEALING_IPX7, REGRESSION)
GATE_ORDER = {gate: i for i, gate in enumerate(GATES, start=1)}


class RuleStatus(enum.StrEnum):
    passed = "pass"
    failed = "fail"
    flagged = "flag"


class OverallStatus(enum.StrEnum):
    passed = "passed"
    passed_with_flags = "passed_with_flags"
    failed = "failed"


@dataclass(frozen=True)
class RuleResult:
    gate: str
    gate_order: int
    rule: str
    description: str
    status: RuleStatus
    measured_value: float | bool | None
    unit: str | None
    # A number (one-sided limit), {"min", "max"}, {"equals"}, or None if there is none.
    threshold: Any
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RegressionOverride:
    reason: str
    approved_by: str


@dataclass(frozen=True)
class Baseline:
    """An earlier, validated version of the same design, in the form diff_design_graphs reads."""

    version: int
    graph: dict[str, Any]


@dataclass(frozen=True)
class ValidationInput:
    spec: dict[str, Any]
    metrics: dict[str, Any]
    features: list[Any]
    mates: list[Any]
    roundtrip: dict[str, Any]
    rules: Rules
    # For the regression gate only.
    graph: dict[str, Any] | None = None
    baseline: Baseline | None = None
    baseline_error: str | None = None  # a baseline exists but cannot be compared: why
    regression_override: RegressionOverride | None = None
