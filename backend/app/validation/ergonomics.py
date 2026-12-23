"""Gate 3: the dimensions the user holds, as chosen in the spec, within human-factors bounds."""
from __future__ import annotations

from app.validation.limits import check_number, dig
from app.validation.types import RuleResult, ValidationInput


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    return [
        check_number(
            rule,
            dig(inp.spec, path),
            f"spec.{path}",
            inp.rules,
            details={"measured_on_solid": dig(inp.metrics, path)},
        )
        for rule, path in (
            ("ergonomics.handle_diameter", "handle.grip_diameter_mm"),
            ("ergonomics.handle_length", "handle.length_mm"),
        )
    ]
