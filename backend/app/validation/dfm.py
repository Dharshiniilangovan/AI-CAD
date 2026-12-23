"""Gate 2: manufacturability. Undercuts are a known gap (see gaps.py), so no rule covers them."""
from __future__ import annotations

from app.validation.limits import check_number, dig
from app.validation.types import RuleResult, ValidationInput


def evaluate(inp: ValidationInput) -> list[RuleResult]:
    wall, draft = "handle.min_wall_thickness_mm", "handle.measured_draft_angle_deg"
    return [
        check_number(
            "dfm.min_wall_thickness",
            dig(inp.metrics, wall),
            f"metrics.{wall}",
            inp.rules,
            details={
                "at_z_mm": dig(inp.metrics, "handle.min_wall_at_z_mm"),
                "spec_value": dig(inp.spec, "handle.wall_thickness_mm"),
            },
        ),
        check_number(
            "dfm.min_draft_angle",
            dig(inp.metrics, draft),
            f"metrics.{draft}",
            inp.rules,
            details={"spec_value": dig(inp.spec, "handle.draft_angle_deg")},
        ),
    ]
