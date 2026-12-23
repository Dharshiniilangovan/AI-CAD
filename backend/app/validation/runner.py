"""Runs the gates in their fixed order and decides when to stop."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from app.validation import (
    assembly_fit,
    dfm,
    ergonomics,
    geometric_validity,
    regression,
    sealing_ipx7,
)
from app.validation.types import (
    ASSEMBLY_FIT,
    DFM,
    ERGONOMICS,
    GATES,
    GEOMETRIC_VALIDITY,
    REGRESSION,
    SEALING_IPX7,
    OverallStatus,
    RuleResult,
    RuleStatus,
    ValidationInput,
)

EVALUATORS: dict[str, Callable[[ValidationInput], list[RuleResult]]] = {
    GEOMETRIC_VALIDITY: geometric_validity.evaluate,
    DFM: dfm.evaluate,
    ERGONOMICS: ergonomics.evaluate,
    ASSEMBLY_FIT: assembly_fit.evaluate,
    SEALING_IPX7: sealing_ipx7.evaluate,
    REGRESSION: regression.evaluate,
}


@dataclass(frozen=True)
class Outcome:
    overall_status: OverallStatus
    results: list[RuleResult]
    halted_after_gate: str | None
    gates_not_run: list[str]


def overall_status(results: Iterable[RuleResult]) -> OverallStatus:
    statuses = {r.status for r in results}
    if RuleStatus.failed in statuses:
        return OverallStatus.failed
    if RuleStatus.flagged in statuses:
        return OverallStatus.passed_with_flags
    return OverallStatus.passed


def run_gates(inp: ValidationInput, *, halt_on_fail: bool = False) -> Outcome:
    """A failure in gate 1 always stops the run: later measurements of a broken solid would not be
    trustworthy. With halt_on_fail, a failure in any gate does. A flag never stops the run."""
    results: list[RuleResult] = []
    halted_after: str | None = None
    not_run: list[str] = []
    for i, gate in enumerate(GATES):
        found = EVALUATORS[gate](inp)
        results += found
        failed = any(r.status is RuleStatus.failed for r in found)
        rest = list(GATES[i + 1 :])
        if failed and rest and (halt_on_fail or gate == GEOMETRIC_VALIDITY):
            halted_after, not_run = gate, rest
            break
    return Outcome(overall_status(results), results, halted_after, not_run)
